"""API view for admin-only biometric enrollment and consent withdrawal."""

from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Employee
from accounts.permissions import IsSystemAdmin, PasswordChangeNotRequired
from audit.services import log_audit
from shifts.services import org_today

from .models import Biometrics
from .services import (
    BiometricConfigError,
    ImageTooLargeError,
    InvalidImageError,
    MultipleFacesError,
    NoFaceDetectedError,
    extract_and_encrypt_embedding,
    validate_and_read_image,
)

TRUTHY_CONSENT_VALUES = {'true', '1', 'yes', 'on'}


class PayloadTooLargeError(APIException):
    """DRF exception mapping oversized image uploads to HTTP 413."""

    status_code = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    default_detail = 'Image file exceeds the 5 MB limit.'
    default_code = 'image_too_large'


class BiometricServiceUnavailableError(APIException):
    """DRF exception raised when biometric encryption configuration is missing or invalid."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = 'Biometric service is not configured.'
    default_code = 'biometric_not_configured'


class EmployeeBiometricsView(APIView):
    """Admin-only endpoint to enroll/replace embeddings (PUT) or withdraw consent (DELETE)."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, IsSystemAdmin]
    parser_classes = [MultiPartParser, FormParser]

    def put(self, request, pk):
        """Validate image and consent, extract outside any lock, then upsert encrypted embedding."""
        employee = get_object_or_404(Employee.objects.only('id', 'deactivated_at'), pk=pk)
        if employee.deactivated_at is not None:
            return Response(
                {'detail': 'Cannot enroll biometrics for a deactivated employee.'},
                status=status.HTTP_409_CONFLICT,
            )

        raw_consent = request.data.get('consent')
        if not isinstance(raw_consent, str) or raw_consent.strip().lower() not in TRUTHY_CONSENT_VALUES:
            raise ValidationError({'consent': 'Explicit consent (consent=true) is required.'})

        image_file = request.FILES.get('image')
        if image_file is None:
            raise ValidationError({'image': 'An image file is required.'})

        try:
            image_bytes = validate_and_read_image(image_file)
            encrypted_data = extract_and_encrypt_embedding(image_bytes)
        except ImageTooLargeError as exc:
            raise PayloadTooLargeError(str(exc)) from exc
        except InvalidImageError as exc:
            raise ValidationError({'image': str(exc)}) from exc
        except NoFaceDetectedError:
            return Response({'detail': 'no_face'}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
        except MultipleFacesError:
            return Response({'detail': 'multiple_faces'}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
        except BiometricConfigError as exc:
            raise BiometricServiceUnavailableError(str(exc)) from exc

        today = org_today()
        with transaction.atomic():
            # Lock employee only for the DB write; never hold a lock during inference.
            employee = get_object_or_404(Employee.objects.select_for_update(), pk=pk)
            if employee.deactivated_at is not None:
                return Response(
                    {'detail': 'Cannot enroll biometrics for a deactivated employee.'},
                    status=status.HTTP_409_CONFLICT,
                )

            existing = Biometrics.objects.filter(employee=employee).first()
            is_replacement = existing is not None
            if existing is None:
                biometrics = Biometrics.objects.create(
                    employee=employee,
                    encrypted_data=encrypted_data,
                )
            else:
                existing.encrypted_data = encrypted_data
                existing.save(update_fields=['encrypted_data'])
                biometrics = existing

            previous_consent_date = employee.consent_date
            if employee.consent_date is None:
                employee.consent_date = today
                employee.save(update_fields=['consent_date'])

            log_audit(
                actor=request.user,
                action='biometrics.replaced' if is_replacement else 'biometrics.enrolled',
                entity_type='biometrics',
                entity_id=biometrics.id,
                old_value={
                    'employee_id': str(employee.id),
                    'enrolled': is_replacement,
                    'consent_date': previous_consent_date.isoformat() if previous_consent_date else None,
                },
                new_value={
                    'employee_id': str(employee.id),
                    'enrolled': True,
                    'consent_date': employee.consent_date.isoformat(),
                },
            )

        return Response(
            {
                'employee_id': str(employee.id),
                'enrolled': True,
                'consent_date': employee.consent_date.isoformat(),
            },
            status=status.HTTP_200_OK,
        )

    def delete(self, request, pk):
        """Withdraw consent, delete biometrics, and clear consent_date (audited)."""
        with transaction.atomic():
            employee = get_object_or_404(Employee.objects.select_for_update(), pk=pk)
            if employee.deactivated_at is not None:
                return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)

            biometrics = Biometrics.objects.filter(employee=employee).first()
            if biometrics is None and employee.consent_date is None:
                return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)

            previous_consent_date = employee.consent_date
            audit_entity_id = biometrics.id if biometrics is not None else employee.id
            audit_entity_type = 'biometrics' if biometrics is not None else 'employee'
            had_biometrics = biometrics is not None

            if biometrics is not None:
                biometrics.delete()
            if employee.consent_date is not None:
                employee.consent_date = None
                employee.save(update_fields=['consent_date'])

            log_audit(
                actor=request.user,
                action='biometrics.consent_withdrawn',
                entity_type=audit_entity_type,
                entity_id=audit_entity_id,
                old_value={
                    'employee_id': str(employee.id),
                    'enrolled': had_biometrics,
                    'consent_date': previous_consent_date.isoformat() if previous_consent_date else None,
                },
                new_value={
                    'employee_id': str(employee.id),
                    'enrolled': False,
                    'consent_date': None,
                },
            )

        return Response(status=status.HTTP_204_NO_CONTENT)
