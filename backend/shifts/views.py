"""API views for shift management, session timing settings, and shift assignments."""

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

from .models import Shift, ShiftAssignment
from .permissions import IsShiftManager
from .serializers import (
    ShiftAssignmentCreateSerializer,
    ShiftAssignmentSerializer,
    ShiftAssignmentUpdateSerializer,
    ShiftSerializer,
    ShiftSessionSettingsSerializer,
    ShiftWriteSerializer,
)
from .services import (
    active_or_future_assignments,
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
        """Create a shift and record an audit entry."""
        serializer = ShiftWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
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
        """Update shift fields (blocking department change with active/future assignments)."""
        shift = get_object_or_404(Shift.objects.select_related('department'), pk=pk)
        old_value = _shift_audit_snapshot(shift)

        serializer = ShiftWriteSerializer(shift, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)

        new_department = serializer.validated_data.get('department', shift.department)
        if new_department.pk != shift.department_id:
            if active_or_future_assignments().filter(shift=shift).exists():
                return Response(
                    {'detail': 'Cannot change shift department while current or future assignments exist.'},
                    status=status.HTTP_409_CONFLICT,
                )

        with transaction.atomic():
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
        if request.user.role == User.Role.HR:
            shift = get_object_or_404(Shift.objects.select_related('department'), pk=pk)
        else:
            shift = get_object_or_404(managed_shifts_for(request.user).select_related('department'), pk=pk)

        old_value = {
            'grace_period': shift.grace_period,
            'check_in_opens_before': shift.check_in_opens_before,
            'check_out_opens_after': shift.check_out_opens_after,
            'session_duration': shift.session_duration,
        }
        serializer = ShiftSessionSettingsSerializer(data=request.data, context={'shift': shift})
        serializer.is_valid(raise_exception=True)

        fields = ('grace_period', 'check_in_opens_before', 'check_out_opens_after', 'session_duration')
        updated_fields = []
        with transaction.atomic():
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

        shift = serializer.validated_data['shift']
        start_date = serializer.validated_data['start_date']
        end_date = serializer.validated_data.get('end_date')
        today = org_today()

        if start_date <= today:
            raise ValidationError({'start_date': 'Reassignment must start tomorrow at the earliest.'})

        try:
            with transaction.atomic():
                # Lock employee row before reading deactivated_at, department, or assignments.
                employee = get_object_or_404(Employee.objects.select_for_update(), pk=employee_pk)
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
