"""Admin-only API views for listing, registering, and revoking capture devices."""

import uuid

from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import IsSystemAdmin, PasswordChangeNotRequired
from audit.services import log_audit
from core.pagination import StandardPageNumberPagination

from .models import Device, generate_device_key, hash_device_key
from .serializers import DeviceCreateSerializer, DeviceSerializer


def _parse_uuid_str(data, key: str) -> uuid.UUID | None:
    """Parse key from mapping data as a strict UUID string, raising 400 otherwise."""
    if not hasattr(data, 'get') or key not in data:
        return None
    raw = data.get(key)
    if not isinstance(raw, str):
        raise ValidationError({key: 'Must be a valid UUID string.'})
    try:
        return uuid.UUID(raw)
    except ValueError as exc:
        raise ValidationError({key: 'Must be a valid UUID string.'}) from exc


def _device_audit_snapshot(device: Device) -> dict:
    """Return a JSON-serializable snapshot of a device without key or key_hash."""
    return {
        'name': device.name,
        'department_id': str(device.department_id),
        'active': device.active,
        'revoked_at': device.revoked_at.isoformat() if device.revoked_at else None,
    }


class DeviceListCreateView(APIView):
    """Admin-only endpoint to list registered devices or register a new device."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, IsSystemAdmin]

    def get(self, request):
        """Return a paginated list of devices with optional department and active filters."""
        queryset = Device.objects.select_related('department').all()

        department_param = request.query_params.get('department')
        if department_param is not None:
            department_uuid = _parse_uuid_str(request.query_params, 'department')
            queryset = queryset.filter(department_id=department_uuid)

        active_param = request.query_params.get('active')
        if active_param is not None:
            normalized = active_param.strip().lower()
            if normalized == 'true':
                queryset = queryset.filter(active=True)
            elif normalized == 'false':
                queryset = queryset.filter(active=False)
            else:
                raise ValidationError({'active': 'Must be "true" or "false".'})

        paginator = StandardPageNumberPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        return paginator.get_paginated_response(DeviceSerializer(page, many=True).data)

    def post(self, request):
        """Register a device, store only the SHA-256 key hash, and return the key once."""
        _parse_uuid_str(request.data, 'department_id')
        serializer = DeviceCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        name = serializer.validated_data['name']
        department = serializer.validated_data['department']
        raw_key = generate_device_key()
        key_hash = hash_device_key(raw_key)

        try:
            with transaction.atomic():
                if Device.objects.filter(department=department, name__iexact=name).exists():
                    return Response(
                        {'detail': 'A device with this name already exists in this department.'},
                        status=status.HTTP_409_CONFLICT,
                    )
                device = Device.objects.create(
                    department=department,
                    name=name,
                    key_hash=key_hash,
                    active=True,
                    revoked_at=None,
                )
                log_audit(
                    actor=request.user,
                    action='device.created',
                    entity_type='device',
                    entity_id=device.id,
                    old_value=None,
                    new_value=_device_audit_snapshot(device),
                )
        except IntegrityError:
            return Response(
                {'detail': 'A device with this name already exists in this department.'},
                status=status.HTTP_409_CONFLICT,
            )

        device = Device.objects.select_related('department').get(pk=device.pk)
        data = DeviceSerializer(device).data
        data['key'] = raw_key
        return Response(data, status=status.HTTP_201_CREATED)


class DeviceRevokeView(APIView):
    """Admin-only endpoint to revoke a capture device's key."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, IsSystemAdmin]

    def post(self, request, pk):
        """Mark a device inactive with revoked_at=now and audit without exposing the key."""
        with transaction.atomic():
            device = get_object_or_404(
                Device.objects.select_for_update(of=('self',)).select_related('department'),
                pk=pk,
            )
            if not device.active or device.revoked_at is not None:
                return Response(
                    {'detail': 'Device is already revoked.'},
                    status=status.HTTP_409_CONFLICT,
                )

            old_value = _device_audit_snapshot(device)
            device.active = False
            device.revoked_at = timezone.now()
            device.save(update_fields=['active', 'revoked_at'])
            log_audit(
                actor=request.user,
                action='device.revoked',
                entity_type='device',
                entity_id=device.id,
                old_value=old_value,
                new_value=_device_audit_snapshot(device),
            )

        return Response(DeviceSerializer(device).data, status=status.HTTP_200_OK)
