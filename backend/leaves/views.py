"""API views for recording, listing, editing, and deleting employee leave."""

import uuid
from datetime import date

from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Employee, User
from accounts.permissions import IsHR, PasswordChangeNotRequired
from attendance.services import LeaveSessionLockedError, sync_attendance_records_for_leave
from audit.services import log_audit
from core.pagination import StandardPageNumberPagination
from shifts.permissions import IsShiftManager
from shifts.services import (
    active_or_future_assignments,
    is_exclusion_violation,
    managed_shifts_for,
    org_today,
)

from .models import Leave
from .serializers import LeaveCreateSerializer, LeaveSerializer, LeaveUpdateSerializer


def _parse_uuid_str(data, key: str, *, required: bool = False) -> uuid.UUID | None:
    """Parse key from mapping data as a strict UUID string, raising 400 otherwise."""
    if not hasattr(data, 'get') or key not in data:
        if required:
            raise ValidationError({key: 'This field is required.'})
        return None
    raw = data.get(key)
    if not isinstance(raw, str):
        raise ValidationError({key: 'Must be a valid UUID string.'})
    try:
        return uuid.UUID(raw)
    except ValueError as exc:
        raise ValidationError({key: 'Must be a valid UUID string.'}) from exc


def _parse_date_param(raw: str, field_name: str) -> date:
    """Parse an ISO date query parameter (YYYY-MM-DD), raising 400 on invalid input."""
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValidationError({field_name: 'Must be a valid ISO date (YYYY-MM-DD).'}) from exc


def _leave_audit_snapshot(leave: Leave) -> dict:
    """Return a JSON-serializable snapshot of a leave record for audit entries."""
    return {
        'employee_id': str(leave.employee_id),
        'start_date': leave.start_date.isoformat(),
        'end_date': leave.end_date.isoformat(),
        'reason': leave.reason,
    }


def _is_employee_in_manager_scope(user: User, employee_id: uuid.UUID, today: date) -> bool:
    """Return True if employee has a current or future assignment on a shift managed today."""
    managed_shifts = managed_shifts_for(user, today)
    return active_or_future_assignments(today).filter(
        shift__in=managed_shifts,
        employee_id=employee_id,
    ).exists()


class LeaveListCreateView(APIView):
    """List leave records (HR/mgr, paginated) or record a new leave range."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, (IsHR | IsShiftManager)]

    def get(self, request):
        """Return a paginated, filtered list of leave records scoped to caller role."""
        today = org_today()
        queryset = Leave.objects.select_related('employee').all()

        managed_shifts = None
        if request.user.role == User.Role.SHIFT_MANAGER:
            managed_shifts = managed_shifts_for(request.user, today)
            scoped_employee_ids = active_or_future_assignments(today).filter(
                shift__in=managed_shifts
            ).values_list('employee_id', flat=True)
            queryset = queryset.filter(employee_id__in=scoped_employee_ids)
            if request.user.employee_id is not None:
                queryset = queryset.exclude(employee_id=request.user.employee_id)

        employee_param = request.query_params.get('employee')
        if employee_param is not None:
            employee_uuid = _parse_uuid_str(request.query_params, 'employee')
            queryset = queryset.filter(employee_id=employee_uuid)

        shift_param = request.query_params.get('shift')
        if shift_param is not None:
            shift_uuid = _parse_uuid_str(request.query_params, 'shift')
            if managed_shifts is not None and not managed_shifts.filter(pk=shift_uuid).exists():
                return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
            shift_employee_ids = active_or_future_assignments(today).filter(
                shift_id=shift_uuid
            ).values_list('employee_id', flat=True)
            queryset = queryset.filter(employee_id__in=shift_employee_ids)

        start_param = request.query_params.get('start_date')
        end_param = request.query_params.get('end_date')
        filter_start = _parse_date_param(start_param, 'start_date') if start_param is not None else None
        filter_end = _parse_date_param(end_param, 'end_date') if end_param is not None else None
        if filter_start is not None and filter_end is not None and filter_end < filter_start:
            raise ValidationError({'end_date': 'end_date cannot be before start_date.'})
        if filter_start is not None:
            queryset = queryset.filter(end_date__gte=filter_start)
        if filter_end is not None:
            queryset = queryset.filter(start_date__lte=filter_end)

        paginator = StandardPageNumberPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        return paginator.get_paginated_response(LeaveSerializer(page, many=True).data)

    def post(self, request):
        """Record a leave range after locking the employee row and checking scope/state."""
        today = org_today()
        employee_uuid = _parse_uuid_str(request.data, 'employee_id')
        if employee_uuid is None:
            serializer = LeaveCreateSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)

        try:
            with transaction.atomic():
                # Lock employee row first before checking scope, self-leave, deactivation, or overlap.
                employee = get_object_or_404(Employee.objects.select_for_update(), pk=employee_uuid)
                if request.user.role == User.Role.SHIFT_MANAGER:
                    if not _is_employee_in_manager_scope(request.user, employee.pk, today):
                        return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
                    if request.user.employee_id == employee.pk:
                        raise PermissionDenied('Shift managers cannot manage their own leave.')
                if employee.deactivated_at is not None:
                    return Response(
                        {'detail': 'Cannot record leave for a deactivated employee.'},
                        status=status.HTTP_409_CONFLICT,
                    )

                serializer = LeaveCreateSerializer(data=request.data)
                serializer.is_valid(raise_exception=True)

                leave = Leave.objects.create(
                    employee=employee,
                    start_date=serializer.validated_data['start_date'],
                    end_date=serializer.validated_data['end_date'],
                    reason=serializer.validated_data['reason'],
                )
                sync_attendance_records_for_leave(
                    employee=employee,
                    old_range=None,
                    new_range=(leave.start_date, leave.end_date),
                    actor=request.user,
                    reason=leave.reason,
                )
                log_audit(
                    actor=request.user,
                    action='leave.created',
                    entity_type='leave',
                    entity_id=leave.id,
                    old_value=None,
                    new_value=_leave_audit_snapshot(leave),
                    reason=leave.reason,
                )
        except LeaveSessionLockedError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_409_CONFLICT)
        except IntegrityError as exc:
            if is_exclusion_violation(exc):
                return Response(
                    {'detail': 'Leave overlaps an existing leave range for this employee.'},
                    status=status.HTTP_409_CONFLICT,
                )
            raise

        leave = Leave.objects.select_related('employee').get(pk=leave.pk)
        return Response(LeaveSerializer(leave).data, status=status.HTTP_201_CREATED)


class LeaveDetailView(APIView):
    """Edit or cancel an existing leave record (HR, or scoped mgr for non-self employees)."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, (IsHR | IsShiftManager)]

    def patch(self, request, pk):
        """Update a leave range after locking employee -> leave and checking invariants."""
        today = org_today()
        peek = get_object_or_404(Leave.objects.only('id', 'employee_id'), pk=pk)

        try:
            with transaction.atomic():
                # Lock order: employee -> leave.
                employee = get_object_or_404(Employee.objects.select_for_update(), pk=peek.employee_id)
                leave = get_object_or_404(
                    Leave.objects.select_for_update(of=('self',)).select_related('employee'),
                    pk=pk,
                )
                if request.user.role == User.Role.SHIFT_MANAGER:
                    if not _is_employee_in_manager_scope(request.user, employee.pk, today):
                        return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
                    if request.user.employee_id == employee.pk:
                        raise PermissionDenied('Shift managers cannot manage their own leave.')
                if employee.deactivated_at is not None:
                    return Response(
                        {'detail': 'Cannot edit leave for a deactivated employee.'},
                        status=status.HTTP_409_CONFLICT,
                    )

                old_range = (leave.start_date, leave.end_date)
                old_snapshot = _leave_audit_snapshot(leave)
                serializer = LeaveUpdateSerializer(data=request.data, context={'leave': leave})
                serializer.is_valid(raise_exception=True)

                for field in ('start_date', 'end_date', 'reason'):
                    if field in serializer.validated_data:
                        setattr(leave, field, serializer.validated_data[field])
                leave.save(update_fields=['start_date', 'end_date', 'reason'])
                sync_attendance_records_for_leave(
                    employee=employee,
                    old_range=old_range,
                    new_range=(leave.start_date, leave.end_date),
                    actor=request.user,
                    reason=leave.reason,
                )
                log_audit(
                    actor=request.user,
                    action='leave.updated',
                    entity_type='leave',
                    entity_id=leave.id,
                    old_value=old_snapshot,
                    new_value=_leave_audit_snapshot(leave),
                    reason=leave.reason,
                )
        except LeaveSessionLockedError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_409_CONFLICT)
        except IntegrityError as exc:
            if is_exclusion_violation(exc):
                return Response(
                    {'detail': 'Leave overlaps an existing leave range for this employee.'},
                    status=status.HTTP_409_CONFLICT,
                )
            raise

        leave = Leave.objects.select_related('employee').get(pk=leave.pk)
        return Response(LeaveSerializer(leave).data, status=status.HTTP_200_OK)

    def delete(self, request, pk):
        """Cancel a leave range after locking employee -> leave and auditing the deletion."""
        today = org_today()
        peek = get_object_or_404(Leave.objects.only('id', 'employee_id'), pk=pk)

        raw_reason = None
        if hasattr(request.data, 'get') and 'reason' in request.data:
            raw_reason = request.data.get('reason')
        elif 'reason' in request.query_params:
            raw_reason = request.query_params.get('reason')

        if raw_reason is not None and not isinstance(raw_reason, str):
            raise ValidationError({'reason': 'Must be a string.'})
        audit_reason = raw_reason.strip() if isinstance(raw_reason, str) else ''

        try:
            with transaction.atomic():
                # Lock order: employee -> leave -> session -> record.
                employee = get_object_or_404(Employee.objects.select_for_update(), pk=peek.employee_id)
                leave = get_object_or_404(Leave.objects.select_for_update(), pk=pk)
                if request.user.role == User.Role.SHIFT_MANAGER:
                    if not _is_employee_in_manager_scope(request.user, employee.pk, today):
                        return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
                    if request.user.employee_id == employee.pk:
                        raise PermissionDenied('Shift managers cannot manage their own leave.')
                if employee.deactivated_at is not None:
                    return Response(
                        {'detail': 'Cannot delete leave for a deactivated employee.'},
                        status=status.HTTP_409_CONFLICT,
                    )
                if leave.start_date < today and not audit_reason:
                    raise ValidationError(
                        {'reason': 'reason is required when deleting leave covering past dates.'}
                    )

                old_range = (leave.start_date, leave.end_date)
                old_snapshot = _leave_audit_snapshot(leave)
                sync_attendance_records_for_leave(
                    employee=employee,
                    old_range=old_range,
                    new_range=None,
                    actor=request.user,
                    reason=audit_reason or 'leave deleted',
                )
                leave_id = leave.id
                leave.delete()
                log_audit(
                    actor=request.user,
                    action='leave.deleted',
                    entity_type='leave',
                    entity_id=leave_id,
                    old_value=old_snapshot,
                    new_value=None,
                    reason=audit_reason or None,
                )
        except LeaveSessionLockedError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_409_CONFLICT)

        return Response(status=status.HTTP_204_NO_CONTENT)
