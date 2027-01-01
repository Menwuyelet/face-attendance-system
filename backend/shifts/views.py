"""API views for shifts, session settings, shift assignments, and manager substitutions."""

import uuid
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Employee, User
from accounts.permissions import IsHR, PasswordChangeNotRequired
from audit.services import log_audit
from core.pagination import StandardPageNumberPagination

from .models import ManagerSubstitution, Shift, ShiftAssignment
from .permissions import IsShiftManager
from .serializers import (
    ManagerSubstitutionCreateSerializer,
    ManagerSubstitutionSerializer,
    ManagerSubstitutionUpdateSerializer,
    ShiftAssignmentCreateSerializer,
    ShiftAssignmentSerializer,
    ShiftAssignmentUpdateSerializer,
    ShiftSerializer,
    ShiftSessionSettingsSerializer,
    ShiftWriteSerializer,
)
from .services import (
    active_or_future_assignments,
    active_or_future_substitutions,
    is_exclusion_violation,
    managed_shifts_for,
    org_today,
)


def _shift_audit_snapshot(shift: Shift) -> dict:
    """Return a JSON-serializable snapshot of a shift for audit records."""
    return {
        'name': shift.name,
        'department_id': str(shift.department_id),
        'manager_id': str(shift.manager_id),
        'start_time': shift.start_time.isoformat(),
        'end_time': shift.end_time.isoformat(),
        'working_days': shift.working_days,
        'grace_period': shift.grace_period,
        'check_in_opens_before': shift.check_in_opens_before,
        'check_out_opens_after': shift.check_out_opens_after,
        'session_duration': shift.session_duration,
    }


def _assignment_audit_snapshot(assignment: ShiftAssignment) -> dict:
    """Return a JSON-serializable snapshot of a shift assignment for audit records."""
    return {
        'employee_id': str(assignment.employee_id),
        'shift_id': str(assignment.shift_id),
        'start_date': assignment.start_date.isoformat(),
        'end_date': assignment.end_date.isoformat() if assignment.end_date else None,
    }


def _parse_optional_uuid(data, key: str) -> uuid.UUID | None:
    """Parse key from request data as a UUID string, raising 400 for any non-UUID value."""
    if not hasattr(data, 'get') or key not in data:
        return None
    raw = data.get(key)
    if not isinstance(raw, str):
        raise ValidationError({key: 'Must be a valid UUID string.'})
    try:
        return uuid.UUID(raw)
    except ValueError as exc:
        raise ValidationError({key: 'Must be a valid UUID string.'}) from exc


def _validate_active_shift_manager(user: User, field_name: str) -> None:
    """Raise ValidationError unless user is an active (unarchived) shift_manager."""
    if user.role != User.Role.SHIFT_MANAGER:
        raise ValidationError({field_name: 'User must have the shift_manager role.'})
    if user.archived_at is not None:
        raise ValidationError({field_name: 'User account must be active (not archived).'})


def _substitution_audit_snapshot(substitution: ManagerSubstitution) -> dict:
    """Return a JSON-serializable snapshot of a manager substitution for audit records."""
    return {
        'shift_id': str(substitution.shift_id),
        'substitute_id': str(substitution.substitute_id),
        'start_date': substitution.start_date.isoformat(),
        'end_date': substitution.end_date.isoformat(),
        'created_by_id': str(substitution.created_by_id),
    }


class ShiftListCreateView(APIView):
    """List shifts (HR/mgr, paginated) or create a shift (HR only)."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, (IsHR | IsShiftManager)]

    def get_permissions(self):
        """Restrict shift creation to HR while allowing HR and shift managers to list."""
        permissions = [IsAuthenticated(), PasswordChangeNotRequired()]
        if self.request.method == 'POST':
            permissions.append(IsHR())
        else:
            permissions.append((IsHR | IsShiftManager)())
        return permissions

    def get(self, request):
        """Return shifts visible to the caller (all for HR; managed today for mgr)."""
        if request.user.role == User.Role.HR:
            queryset = Shift.objects.select_related('department').all()
        else:
            queryset = managed_shifts_for(request.user).select_related('department')

        paginator = StandardPageNumberPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        return paginator.get_paginated_response(ShiftSerializer(page, many=True).data)

    def post(self, request):
        """Create a shift (locking the target manager row) and record an audit entry."""
        manager_uuid = _parse_optional_uuid(request.data, 'manager_id')
        with transaction.atomic():
            # Lock target user before checking role, archived status, and saving.
            locked_manager = (
                User.objects.select_for_update().filter(pk=manager_uuid).first()
                if manager_uuid is not None
                else None
            )
            serializer = ShiftWriteSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            if locked_manager is not None:
                _validate_active_shift_manager(locked_manager, 'manager_id')
            shift = serializer.save()
            log_audit(
                actor=request.user,
                action='shift.created',
                entity_type='shift',
                entity_id=shift.id,
                old_value=None,
                new_value=_shift_audit_snapshot(shift),
            )

        shift = Shift.objects.select_related('department').get(pk=shift.pk)
        return Response(ShiftSerializer(shift).data, status=status.HTTP_201_CREATED)


class ShiftDetailView(APIView):
    """HR-only endpoint to edit a shift definition."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, IsHR]

    def patch(self, request, pk):
        """Update shift fields using lock order user -> shift before checking invariants."""
        today = org_today()
        manager_uuid = _parse_optional_uuid(request.data, 'manager_id')
        with transaction.atomic():
            # Lock order: user (when manager_id is provided) -> shift.
            locked_manager = (
                User.objects.select_for_update().filter(pk=manager_uuid).first()
                if manager_uuid is not None
                else None
            )
            shift = get_object_or_404(
                Shift.objects.select_for_update(of=('self',)).select_related('department'),
                pk=pk,
            )
            old_value = _shift_audit_snapshot(shift)

            serializer = ShiftWriteSerializer(shift, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)

            if locked_manager is not None:
                _validate_active_shift_manager(locked_manager, 'manager_id')

            new_manager = serializer.validated_data.get('manager', shift.manager)
            if new_manager.pk != shift.manager_id:
                if active_or_future_substitutions(new_manager, today).filter(shift=shift).exists():
                    return Response(
                        {'detail': 'Cannot assign a manager who holds a current or future substitution on this shift.'},
                        status=status.HTTP_409_CONFLICT,
                    )

            new_department = serializer.validated_data.get('department', shift.department)
            if new_department.pk != shift.department_id:
                if active_or_future_assignments().filter(shift=shift).exists():
                    return Response(
                        {'detail': 'Cannot change shift department while current or future assignments exist.'},
                        status=status.HTTP_409_CONFLICT,
                    )

            shift = serializer.save()
            log_audit(
                actor=request.user,
                action='shift.updated',
                entity_type='shift',
                entity_id=shift.id,
                old_value=old_value,
                new_value=_shift_audit_snapshot(shift),
            )

        shift = Shift.objects.select_related('department').get(pk=shift.pk)
        return Response(ShiftSerializer(shift).data, status=status.HTTP_200_OK)


class ShiftSessionSettingsView(APIView):
    """Update a shift's session timing settings (HR, or the shift's current manager)."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, (IsHR | IsShiftManager)]

    def patch(self, request, pk):
        """Validate and save session timing offsets, duration, and grace period."""
        fields = ('grace_period', 'check_in_opens_before', 'check_out_opens_after', 'session_duration')
        with transaction.atomic():
            # Lock shift before checking manager scope, snapshotting old_value, or validating timing.
            shift = get_object_or_404(
                Shift.objects.select_for_update(of=('self',)).order_by().select_related('department'),
                pk=pk,
            )
            if (
                request.user.role != User.Role.HR
                and not managed_shifts_for(request.user).filter(pk=shift.pk).exists()
            ):
                return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)

            old_value = {field: getattr(shift, field) for field in fields}
            serializer = ShiftSessionSettingsSerializer(data=request.data, context={'shift': shift})
            serializer.is_valid(raise_exception=True)

            updated_fields = []
            for field in fields:
                if field in serializer.validated_data:
                    setattr(shift, field, serializer.validated_data[field])
                    updated_fields.append(field)
            if updated_fields:
                shift.save(update_fields=updated_fields)
            new_value = {field: getattr(shift, field) for field in fields}
            log_audit(
                actor=request.user,
                action='shift.session_settings_updated',
                entity_type='shift',
                entity_id=shift.id,
                old_value=old_value,
                new_value=new_value,
            )

        return Response(ShiftSerializer(shift).data, status=status.HTTP_200_OK)


class EmployeeShiftAssignmentListCreateView(APIView):
    """HR-only endpoint to view assignment history or assign/reassign an employee."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, IsHR]

    def get(self, request, employee_pk):
        """Return a paginated shift assignment history for the given employee."""
        employee = get_object_or_404(Employee, pk=employee_pk)
        assignments = ShiftAssignment.objects.select_related('shift').filter(employee=employee)
        paginator = StandardPageNumberPagination()
        page = paginator.paginate_queryset(assignments, request, view=self)
        return paginator.get_paginated_response(ShiftAssignmentSerializer(page, many=True).data)

    def post(self, request, employee_pk):
        """Assign an employee to a same-department shift starting tomorrow or later."""
        serializer = ShiftAssignmentCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        shift_id = serializer.validated_data['shift'].pk
        start_date = serializer.validated_data['start_date']
        end_date = serializer.validated_data.get('end_date')
        today = org_today()

        if start_date <= today:
            raise ValidationError({'start_date': 'Reassignment must start tomorrow at the earliest.'})

        try:
            with transaction.atomic():
                # Lock order: employee -> shift; re-check invariants after locking.
                employee = get_object_or_404(Employee.objects.select_for_update(), pk=employee_pk)
                shift = get_object_or_404(Shift.objects.select_for_update(of=('self',)).order_by(), pk=shift_id)
                if employee.deactivated_at is not None:
                    return Response(
                        {'detail': 'Cannot assign a shift to a deactivated employee.'},
                        status=status.HTTP_409_CONFLICT,
                    )
                if shift.department_id != employee.department_id:
                    raise ValidationError({'shift_id': 'Employee and shift must be in the same department.'})

                # End an overlapping current assignment the day before the new start date.
                current_assignment = (
                    ShiftAssignment.objects.select_for_update()
                    .filter(employee=employee, start_date__lte=today)
                    .filter(id__in=active_or_future_assignments(start_date).values('id'))
                    .first()
                )
                if current_assignment is not None:
                    old_snapshot = _assignment_audit_snapshot(current_assignment)
                    current_assignment.end_date = start_date - timedelta(days=1)
                    current_assignment.save(update_fields=['end_date'])
                    log_audit(
                        actor=request.user,
                        action='shift_assignment.updated',
                        entity_type='shift_assignment',
                        entity_id=current_assignment.id,
                        old_value=old_snapshot,
                        new_value=_assignment_audit_snapshot(current_assignment),
                        reason='Reassigned to a new shift',
                    )

                assignment = ShiftAssignment.objects.create(
                    employee=employee,
                    shift=shift,
                    start_date=start_date,
                    end_date=end_date,
                )
                log_audit(
                    actor=request.user,
                    action='shift_assignment.created',
                    entity_type='shift_assignment',
                    entity_id=assignment.id,
                    old_value=None,
                    new_value=_assignment_audit_snapshot(assignment),
                )
        except IntegrityError as exc:
            if is_exclusion_violation(exc):
                return Response(
                    {'detail': 'Shift assignment overlaps an existing assignment for this employee.'},
                    status=status.HTTP_409_CONFLICT,
                )
            raise

        assignment = ShiftAssignment.objects.select_related('shift').get(pk=assignment.pk)
        return Response(ShiftAssignmentSerializer(assignment).data, status=status.HTTP_201_CREATED)


class ShiftAssignmentDetailView(APIView):
    """HR-only endpoint to update end_date on a current or future shift assignment."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, IsHR]

    def patch(self, request, pk):
        """Update end_date on a non-past assignment, mapping overlaps to 409."""
        assignment = get_object_or_404(ShiftAssignment.objects.select_related('shift'), pk=pk)
        today = org_today()
        if assignment.end_date is not None and assignment.end_date < today:
            return Response(
                {'detail': 'Past shift assignments cannot be edited.'},
                status=status.HTTP_409_CONFLICT,
            )

        serializer = ShiftAssignmentUpdateSerializer(
            data=request.data,
            context={'assignment': assignment},
        )
        serializer.is_valid(raise_exception=True)

        old_snapshot = _assignment_audit_snapshot(assignment)
        try:
            with transaction.atomic():
                assignment.end_date = serializer.validated_data['end_date']
                assignment.save(update_fields=['end_date'])
                log_audit(
                    actor=request.user,
                    action='shift_assignment.updated',
                    entity_type='shift_assignment',
                    entity_id=assignment.id,
                    old_value=old_snapshot,
                    new_value=_assignment_audit_snapshot(assignment),
                )
        except IntegrityError as exc:
            if is_exclusion_violation(exc):
                return Response(
                    {'detail': 'Shift assignment overlaps an existing assignment for this employee.'},
                    status=status.HTTP_409_CONFLICT,
                )
            raise

        return Response(ShiftAssignmentSerializer(assignment).data, status=status.HTTP_200_OK)


class ShiftSubstitutionListCreateView(APIView):
    """HR-only endpoint to list or create temporary manager substitutions for a shift."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, IsHR]

    def get(self, request, shift_pk):
        """Return a paginated list of manager substitutions for the given shift."""
        shift = get_object_or_404(Shift, pk=shift_pk)
        substitutions = ManagerSubstitution.objects.select_related('substitute').filter(shift=shift)
        paginator = StandardPageNumberPagination()
        page = paginator.paginate_queryset(substitutions, request, view=self)
        return paginator.get_paginated_response(ManagerSubstitutionSerializer(page, many=True).data)

    def post(self, request, shift_pk):
        """Create a manager substitution (lock order: user -> shift) and audit it."""
        today = org_today()
        substitute_uuid = _parse_optional_uuid(request.data, 'substitute_id')

        try:
            with transaction.atomic():
                # Lock order: user (substitute) -> shift.
                locked_substitute = (
                    User.objects.select_for_update().filter(pk=substitute_uuid).first()
                    if substitute_uuid is not None
                    else None
                )
                shift = get_object_or_404(Shift.objects.select_for_update(of=('self',)).order_by(), pk=shift_pk)

                serializer = ManagerSubstitutionCreateSerializer(
                    data=request.data,
                    context={'today': today},
                )
                serializer.is_valid(raise_exception=True)

                if locked_substitute is not None:
                    _validate_active_shift_manager(locked_substitute, 'substitute_id')
                    if locked_substitute.pk == shift.manager_id:
                        raise ValidationError(
                            {'substitute_id': 'Substitute cannot be the shift\'s regular manager.'}
                        )

                substitution = ManagerSubstitution.objects.create(
                    shift=shift,
                    substitute=locked_substitute,
                    start_date=serializer.validated_data['start_date'],
                    end_date=serializer.validated_data['end_date'],
                    created_by=request.user,
                )
                log_audit(
                    actor=request.user,
                    action='manager_substitution.created',
                    entity_type='manager_substitution',
                    entity_id=substitution.id,
                    old_value=None,
                    new_value=_substitution_audit_snapshot(substitution),
                )
        except IntegrityError as exc:
            if is_exclusion_violation(exc):
                return Response(
                    {'detail': 'Substitution overlaps an existing substitution for this shift.'},
                    status=status.HTTP_409_CONFLICT,
                )
            raise

        substitution = ManagerSubstitution.objects.select_related('substitute').get(pk=substitution.pk)
        return Response(ManagerSubstitutionSerializer(substitution).data, status=status.HTTP_201_CREATED)


class ShiftSubstitutionDetailView(APIView):
    """HR-only endpoint to edit or cancel a manager substitution."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, IsHR]

    def patch(self, request, pk):
        """Update an upcoming substitution or extend/shorten end_date of an ongoing one."""
        today = org_today()
        peek = get_object_or_404(
            ManagerSubstitution.objects.only('id', 'shift_id', 'substitute_id'),
            pk=pk,
        )
        substitute_uuid = _parse_optional_uuid(request.data, 'substitute_id')

        try:
            with transaction.atomic():
                # Lock order: user (when substitute_id is provided) -> shift -> substitution.
                locked_substitute = (
                    User.objects.select_for_update().filter(pk=substitute_uuid).first()
                    if substitute_uuid is not None
                    else None
                )
                shift = get_object_or_404(Shift.objects.select_for_update(of=('self',)).order_by(), pk=peek.shift_id)
                substitution = get_object_or_404(
                    ManagerSubstitution.objects.select_for_update(of=('self',)).select_related('substitute'),
                    pk=pk,
                )
                if substitution.end_date < today:
                    return Response(
                        {'detail': 'Past substitutions cannot be edited.'},
                        status=status.HTTP_409_CONFLICT,
                    )

                old_snapshot = _substitution_audit_snapshot(substitution)
                serializer = ManagerSubstitutionUpdateSerializer(
                    data=request.data,
                    context={'substitution': substitution, 'shift': shift, 'today': today},
                )
                serializer.is_valid(raise_exception=True)

                new_substitute = serializer.validated_data.get('substitute', substitution.substitute)
                if locked_substitute is not None and new_substitute.pk == locked_substitute.pk:
                    _validate_active_shift_manager(locked_substitute, 'substitute_id')
                    if locked_substitute.pk == shift.manager_id:
                        raise ValidationError(
                            {'substitute_id': 'Substitute cannot be the shift\'s regular manager.'}
                        )
                    substitution.substitute = locked_substitute

                if 'start_date' in serializer.validated_data:
                    substitution.start_date = serializer.validated_data['start_date']
                if 'end_date' in serializer.validated_data:
                    substitution.end_date = serializer.validated_data['end_date']

                substitution.save(update_fields=['substitute', 'start_date', 'end_date'])
                log_audit(
                    actor=request.user,
                    action='manager_substitution.updated',
                    entity_type='manager_substitution',
                    entity_id=substitution.id,
                    old_value=old_snapshot,
                    new_value=_substitution_audit_snapshot(substitution),
                )
        except IntegrityError as exc:
            if is_exclusion_violation(exc):
                return Response(
                    {'detail': 'Substitution overlaps an existing substitution for this shift.'},
                    status=status.HTTP_409_CONFLICT,
                )
            raise

        substitution = ManagerSubstitution.objects.select_related('substitute').get(pk=substitution.pk)
        return Response(ManagerSubstitutionSerializer(substitution).data, status=status.HTTP_200_OK)

    def delete(self, request, pk):
        """Cancel a substitution only if it has not yet started (start_date > today)."""
        today = org_today()
        with transaction.atomic():
            substitution = get_object_or_404(
                ManagerSubstitution.objects.select_for_update(),
                pk=pk,
            )
            if substitution.start_date <= today:
                return Response(
                    {'detail': 'Cannot cancel a substitution that has already started.'},
                    status=status.HTTP_409_CONFLICT,
                )
            old_snapshot = _substitution_audit_snapshot(substitution)
            substitution_id = substitution.id
            substitution.delete()
            log_audit(
                actor=request.user,
                action='manager_substitution.deleted',
                entity_type='manager_substitution',
                entity_id=substitution_id,
                old_value=old_snapshot,
                new_value=None,
            )

        return Response(status=status.HTTP_204_NO_CONTENT)
