"""API views for sessions, manual entries, session review, and attendance records."""

import csv
import uuid
from datetime import date, timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from accounts.models import Employee, User
from accounts.permissions import IsHR, PasswordChangeNotRequired
from audit.services import log_audit
from biometrics.services import (
    BiometricConfigError,
    ImageTooLargeError,
    InvalidImageError,
    get_face_service,
    validate_and_read_image,
)
from biometrics.views import BiometricServiceUnavailableError, PayloadTooLargeError
from core.pagination import StandardPageNumberPagination
from devices.authentication import DeviceAuthentication
from devices.models import Device
from devices.permissions import IsAuthenticatedDevice
from leaves.models import Leave
from shifts.models import Shift, ShiftAssignment
from shifts.permissions import IsShiftManager
from shifts.services import managed_shifts_for

from .models import AttendanceEvent, Record, Session
from .serializers import (
    AttendanceEventSerializer,
    ManualEntrySerializer,
    RecordCorrectionSerializer,
    RecordSerializer,
    SessionCreateSerializer,
    SessionSerializer,
    SessionUpdateSerializer,
)
from .services import (
    annotate_records,
    build_scan_candidates,
    calculate_check_in_status,
    calculate_session_windows,
    event_snapshot,
    filter_records_for_manager,
    filter_sessions_for_manager,
    format_org_timestamp,
    get_open_sessions_for_employee,
    is_check_in_session_missed,
    match_probe_embedding,
    org_date,
    record_snapshot,
    session_overlaps_sibling,
    session_snapshot,
)
from .tasks import mark_check_in_absences


def _parse_uuid_str(data, key: str) -> uuid.UUID | None:
    """Parse key from mapping data as a strict UUID string, raising 400 for non-UUID values."""
    if not hasattr(data, 'get') or key not in data:
        return None
    raw = data.get(key)
    if not isinstance(raw, str):
        raise ValidationError({key: 'Must be a valid UUID string.'})
    try:
        return uuid.UUID(raw)
    except ValueError as exc:
        raise ValidationError({key: 'Must be a valid UUID string.'}) from exc


def _parse_date_param(raw: str, field_name: str) -> date:
    """Parse an ISO date query parameter (YYYY-MM-DD), raising 400 on invalid format."""
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValidationError({field_name: 'Must be a valid ISO date (YYYY-MM-DD).'}) from exc


def _manager_can_access(user: User, shift_id: uuid.UUID, target_date: date) -> bool:
    """Return True if user manages shift_id on target_date (directly or via substitution)."""
    return managed_shifts_for(user, target_date).filter(pk=shift_id).exists()


def _serialize_session_detail(session: Session) -> dict:
    """Serialize session fields alongside its annotated daily records and events."""
    records = annotate_records(
        Record.objects.select_related('shift', 'employee')
        .filter(shift_id=session.shift_id, date=session.date)
    )
    events = AttendanceEvent.objects.select_related('employee').filter(session_id=session.id)
    data = SessionSerializer(session).data
    data['records'] = RecordSerializer(records, many=True).data
    data['events'] = AttendanceEventSerializer(events, many=True).data
    return data


class SessionListCreateView(APIView):
    """List sessions (HR/mgr, paginated) or manually create a missing session."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, (IsHR | IsShiftManager)]

    def get(self, request):
        """Return a paginated, filtered list of sessions scoped to caller role."""
        queryset = Session.objects.select_related('shift').all()
        if request.user.role == User.Role.SHIFT_MANAGER:
            queryset = filter_sessions_for_manager(queryset, request.user)

        filter_date = None
        date_param = request.query_params.get('date')
        if date_param is not None:
            filter_date = _parse_date_param(date_param, 'date')
            queryset = queryset.filter(date=filter_date)

        shift_param = request.query_params.get('shift')
        if shift_param is not None:
            shift_uuid = _parse_uuid_str(request.query_params, 'shift')
            if request.user.role == User.Role.SHIFT_MANAGER:
                if filter_date is not None:
                    if not _manager_can_access(request.user, shift_uuid, filter_date):
                        return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
                elif not queryset.filter(shift_id=shift_uuid).exists():
                    return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
            queryset = queryset.filter(shift_id=shift_uuid)

        type_param = request.query_params.get('type')
        if type_param is not None:
            if type_param not in Session.Type.values:
                raise ValidationError({'type': f'Must be one of {Session.Type.values}.'})
            queryset = queryset.filter(type=type_param)

        status_param = request.query_params.get('status')
        if status_param is not None:
            if status_param not in Session.Status.values:
                raise ValidationError({'status': f'Must be one of {Session.Status.values}.'})
            queryset = queryset.filter(status=status_param)

        paginator = StandardPageNumberPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        return paginator.get_paginated_response(SessionSerializer(page, many=True).data)

    def post(self, request):
        """Manually create a missing session (no auto-create), setting status from current time."""
        shift_uuid = _parse_uuid_str(request.data, 'shift_id')
        serializer = SessionCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        target_date = serializer.validated_data['date']
        session_type = serializer.validated_data['type']
        now = timezone.now()
        today = org_date(now)
        if target_date < today - timedelta(days=7) or target_date > today + timedelta(days=2):
            raise ValidationError({'date': 'date must be between 7 days ago and 2 days ahead.'})

        try:
            with transaction.atomic():
                # Lock shift before checking scope, duplicates, overlap, and inserting.
                shift = get_object_or_404(Shift.objects.select_for_update(of=('self',)).order_by(), pk=shift_uuid)
                if request.user.role == User.Role.SHIFT_MANAGER:
                    if not _manager_can_access(request.user, shift.pk, target_date):
                        return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)

                if Session.objects.filter(shift=shift, date=target_date, type=session_type).exists():
                    return Response(
                        {'detail': 'A session for this shift, date, and type already exists.'},
                        status=status.HTTP_409_CONFLICT,
                    )

                (in_open, in_close), (out_open, out_close) = calculate_session_windows(shift, target_date)
                default_open, default_close = (
                    (in_open, in_close) if session_type == Session.Type.IN else (out_open, out_close)
                )
                opening_time = serializer.validated_data.get('opening_time', default_open)
                close_time = serializer.validated_data.get('close_time', default_close)
                if close_time <= opening_time:
                    raise ValidationError({'close_time': 'close_time must be after opening_time.'})

                if session_overlaps_sibling(shift, opening_time, close_time):
                    return Response(
                        {'detail': 'Session times overlap another session for this shift.'},
                        status=status.HTTP_409_CONFLICT,
                    )

                opened_at = None
                closed_at = None
                pending_review_at = None
                if now < opening_time:
                    session_status = Session.Status.SCHEDULED
                elif now < close_time:
                    session_status = Session.Status.OPEN
                    opened_at = now
                else:
                    # Whole window already passed: create as missed with no absence job.
                    session_status = Session.Status.PENDING_REVIEW
                    pending_review_at = now

                session = Session.objects.create(
                    shift=shift,
                    date=target_date,
                    type=session_type,
                    opening_time=opening_time,
                    close_time=close_time,
                    opened_at=opened_at,
                    closed_at=closed_at,
                    pending_review_at=pending_review_at,
                    status=session_status,
                )
                log_audit(
                    actor=request.user,
                    action='session.created',
                    entity_type='session',
                    entity_id=session.id,
                    old_value=None,
                    new_value=session_snapshot(session),
                )
        except IntegrityError:
            return Response(
                {'detail': 'A session for this shift, date, and type already exists.'},
                status=status.HTTP_409_CONFLICT,
            )

        warnings = []
        if target_date.isoweekday() not in shift.working_days:
            warnings.append("Date is not in the shift's configured working_days.")

        session = Session.objects.select_related('shift').get(pk=session.pk)
        data = SessionSerializer(session).data
        data['warnings'] = warnings
        return Response(data, status=status.HTTP_201_CREATED)


class SessionDetailView(APIView):
    """Retrieve session details (with records/events) or edit planned times."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, (IsHR | IsShiftManager)]

    def get(self, request, pk):
        """Return session details with records and append-only events."""
        session = get_object_or_404(Session.objects.select_related('shift'), pk=pk)
        if request.user.role == User.Role.SHIFT_MANAGER:
            if not _manager_can_access(request.user, session.shift_id, session.date):
                return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
        return Response(_serialize_session_detail(session), status=status.HTTP_200_OK)

    def patch(self, request, pk):
        """Edit planned times on a scheduled session, or close_time on an open session."""
        peek = get_object_or_404(Session.objects.only('id', 'shift_id', 'date'), pk=pk)
        now = timezone.now()

        with transaction.atomic():
            # Lock order: shift -> session.
            shift = get_object_or_404(Shift.objects.select_for_update(of=('self',)).order_by(), pk=peek.shift_id)
            session = get_object_or_404(
                Session.objects.select_for_update(of=('self',)).select_related('shift'),
                pk=pk,
            )
            if request.user.role == User.Role.SHIFT_MANAGER:
                if not _manager_can_access(request.user, shift.pk, session.date):
                    return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)

            if session.status not in (Session.Status.SCHEDULED, Session.Status.OPEN):
                return Response(
                    {'detail': 'Only scheduled or open session times can be edited.'},
                    status=status.HTTP_409_CONFLICT,
                )

            serializer = SessionUpdateSerializer(
                data=request.data,
                context={'session': session, 'now': now},
            )
            serializer.is_valid(raise_exception=True)

            new_open = serializer.validated_data.get('opening_time', session.opening_time)
            new_close = serializer.validated_data.get('close_time', session.close_time)
            if session_overlaps_sibling(shift, new_open, new_close, exclude_session_id=session.pk):
                return Response(
                    {'detail': 'Session times overlap another session for this shift.'},
                    status=status.HTTP_409_CONFLICT,
                )

            old_value = session_snapshot(session)
            session.opening_time = new_open
            session.close_time = new_close
            session.save(update_fields=['opening_time', 'close_time'])
            log_audit(
                actor=request.user,
                action='session.updated',
                entity_type='session',
                entity_id=session.id,
                old_value=old_value,
                new_value=session_snapshot(session),
            )

        return Response(SessionSerializer(session).data, status=status.HTTP_200_OK)


class SessionOpenView(APIView):
    """Manually open a scheduled session before its planned opening_time."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, (IsHR | IsShiftManager)]

    def post(self, request, pk):
        """Transition scheduled -> open, keeping planned times and storing opened_at."""
        peek = get_object_or_404(Session.objects.only('id', 'shift_id'), pk=pk)
        now = timezone.now()

        with transaction.atomic():
            # Lock order: shift -> session.
            shift = get_object_or_404(Shift.objects.select_for_update(of=('self',)).order_by(), pk=peek.shift_id)
            session = get_object_or_404(
                Session.objects.select_for_update(of=('self',)).select_related('shift'),
                pk=pk,
            )
            if request.user.role == User.Role.SHIFT_MANAGER:
                if not _manager_can_access(request.user, shift.pk, session.date):
                    return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
            if session.status != Session.Status.SCHEDULED:
                return Response(
                    {'detail': 'Only a scheduled session can be opened.'},
                    status=status.HTTP_409_CONFLICT,
                )
            if session.close_time <= now:
                return Response(
                    {'detail': 'Cannot open a session whose close_time has already passed.'},
                    status=status.HTTP_409_CONFLICT,
                )
            if now < session.opening_time - timedelta(minutes=60):
                return Response(
                    {'detail': 'Cannot open a session more than 60 minutes before opening_time.'},
                    status=status.HTTP_409_CONFLICT,
                )

            old_value = session_snapshot(session)
            session.status = Session.Status.OPEN
            session.opened_at = now
            session.save(update_fields=['status', 'opened_at'])
            log_audit(
                actor=request.user,
                action='session.opened',
                entity_type='session',
                entity_id=session.id,
                old_value=old_value,
                new_value=session_snapshot(session),
            )

        return Response(SessionSerializer(session).data, status=status.HTTP_200_OK)


class SessionCloseView(APIView):
    """Manually close an open session before its planned close_time."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, (IsHR | IsShiftManager)]

    def post(self, request, pk):
        """Close an open session, storing closed_at and enqueueing absences for check-in."""
        peek = get_object_or_404(Session.objects.only('id', 'shift_id'), pk=pk)
        now = timezone.now()

        with transaction.atomic():
            # Lock order: shift -> session.
            shift = get_object_or_404(Shift.objects.select_for_update(of=('self',)).order_by(), pk=peek.shift_id)
            session = get_object_or_404(
                Session.objects.select_for_update(of=('self',)).select_related('shift'),
                pk=pk,
            )
            if request.user.role == User.Role.SHIFT_MANAGER:
                if not _manager_can_access(request.user, shift.pk, session.date):
                    return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
            if session.status != Session.Status.OPEN:
                return Response(
                    {'detail': 'Only an open session can be closed.'},
                    status=status.HTTP_409_CONFLICT,
                )

            old_value = session_snapshot(session)
            session.closed_at = now
            if session.type == Session.Type.IN:
                session.status = Session.Status.CLOSED
                session.save(update_fields=['status', 'closed_at'])
                log_audit(
                    actor=request.user,
                    action='session.closed',
                    entity_type='session',
                    entity_id=session.id,
                    old_value=old_value,
                    new_value=session_snapshot(session),
                )
                sid = str(session.id)
                transaction.on_commit(lambda sid=sid: mark_check_in_absences.delay(sid))
            else:
                session.status = Session.Status.PENDING_REVIEW
                session.pending_review_at = now
                session.save(update_fields=['status', 'closed_at', 'pending_review_at'])
                log_audit(
                    actor=request.user,
                    action='session.pending_review',
                    entity_type='session',
                    entity_id=session.id,
                    old_value=old_value,
                    new_value=session_snapshot(session),
                )

        return Response(SessionSerializer(session).data, status=status.HTTP_200_OK)


class SessionApproveView(APIView):
    """Approve a pending_review session (only the session's manager on session.date)."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, (IsHR | IsShiftManager)]

    def post(self, request, pk):
        """Transition pending_review -> approved for the session's manager; HR gets 403."""
        if request.user.role == User.Role.HR:
            raise PermissionDenied('HR cannot approve sessions.')

        peek = get_object_or_404(Session.objects.only('id', 'shift_id'), pk=pk)
        now = timezone.now()

        with transaction.atomic():
            # Lock order: shift -> session.
            shift = get_object_or_404(Shift.objects.select_for_update(of=('self',)).order_by(), pk=peek.shift_id)
            session = get_object_or_404(
                Session.objects.select_for_update(of=('self',)).select_related('shift'),
                pk=pk,
            )
            if not _manager_can_access(request.user, shift.pk, session.date):
                return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
            if session.status != Session.Status.PENDING_REVIEW:
                return Response(
                    {'detail': 'Only a pending_review session can be approved.'},
                    status=status.HTTP_409_CONFLICT,
                )

            old_value = session_snapshot(session)
            session.status = Session.Status.APPROVED
            session.approved_by = request.user
            session.approved_at = now
            session.save(update_fields=['status', 'approved_by', 'approved_at'])
            log_audit(
                actor=request.user,
                action='session.approved',
                entity_type='session',
                entity_id=session.id,
                old_value=old_value,
                new_value=session_snapshot(session),
            )

        return Response(SessionSerializer(session).data, status=status.HTTP_200_OK)


class SessionManualEntryView(APIView):
    """Add an append-only manual attendance event and create/update the daily record."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, (IsHR | IsShiftManager)]

    def post(self, request, pk):
        """Record a manual check-in or check-out with lock order employee -> shift -> session -> record."""
        employee_uuid = _parse_uuid_str(request.data, 'employee_id')
        serializer = ManualEntrySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        peek = get_object_or_404(Session.objects.only('id', 'shift_id'), pk=pk)
        occurred_at = serializer.validated_data['occurred_at']
        reason = serializer.validated_data['reason']
        now = timezone.now()

        with transaction.atomic():
            # Lock order: employee -> shift -> session -> record.
            employee = get_object_or_404(Employee.objects.select_for_update(), pk=employee_uuid)
            shift = get_object_or_404(Shift.objects.select_for_update(of=('self',)).order_by(), pk=peek.shift_id)
            session = get_object_or_404(
                Session.objects.select_for_update(of=('self',)).select_related('shift'),
                pk=pk,
            )

            if request.user.role == User.Role.SHIFT_MANAGER:
                if not _manager_can_access(request.user, shift.pk, session.date):
                    return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
                if request.user.employee_id == employee.pk:
                    raise PermissionDenied('Shift managers cannot enter their own attendance.')
                if session.status in (Session.Status.APPROVED, Session.Status.FINALIZED_UNREVIEWED):
                    return Response(
                        {'detail': 'Shift managers cannot add manual entries after approval or finalization.'},
                        status=status.HTTP_409_CONFLICT,
                    )

            if session.status == Session.Status.SCHEDULED:
                return Response(
                    {'detail': 'Cannot add manual entries to a scheduled session.'},
                    status=status.HTTP_409_CONFLICT,
                )

            if employee.deactivated_at is not None and org_date(employee.deactivated_at) <= session.date:
                return Response(
                    {'detail': 'Cannot add manual entries for a deactivated employee on or after deactivation date.'},
                    status=status.HTTP_409_CONFLICT,
                )

            assigned = (
                ShiftAssignment.objects.filter(
                    employee=employee,
                    shift=shift,
                    start_date__lte=session.date,
                )
                .filter(Q(end_date__isnull=True) | Q(end_date__gte=session.date))
                .exists()
            )
            if not assigned:
                raise ValidationError({'employee_id': 'Employee is not assigned to this shift on session.date.'})

            if occurred_at > now:
                raise ValidationError({'occurred_at': 'occurred_at cannot be in the future.'})

            in_session = Session.objects.filter(
                shift=shift,
                date=session.date,
                type=Session.Type.IN,
            ).first()
            in_open = (
                in_session.opening_time
                if in_session is not None
                else calculate_session_windows(shift, session.date)[0][0]
            )
            if occurred_at < in_open or occurred_at > in_open + timedelta(hours=24):
                raise ValidationError(
                    {'occurred_at': 'occurred_at must be within 24 hours after check-in opens.'}
                )

            record = (
                Record.objects.select_for_update(of=('self',)).order_by()
                .filter(employee=employee, shift=shift, date=session.date)
                .first()
            )

            if session.type == Session.Type.IN:
                if record is not None and record.check_in_at is not None:
                    return Response(
                        {'detail': 'A check-in timestamp is already recorded; use PATCH /records/{id}/ to correct it.'},
                        status=status.HTTP_409_CONFLICT,
                    )
                if record is not None and record.check_out_at is not None and occurred_at >= record.check_out_at:
                    raise ValidationError({'occurred_at': 'check_in_at must be earlier than check_out_at.'})

                new_status = calculate_check_in_status(shift, session.date, occurred_at)
                if record is None:
                    record = Record.objects.create(
                        shift=shift,
                        date=session.date,
                        employee=employee,
                        status=new_status,
                        check_in_at=occurred_at,
                    )
                    log_audit(
                        actor=request.user,
                        action='record.created',
                        entity_type='record',
                        entity_id=record.id,
                        old_value=None,
                        new_value=record_snapshot(record),
                        reason=reason,
                    )
                else:
                    old_rec = record_snapshot(record)
                    record.check_in_at = occurred_at
                    record.status = new_status
                    record.save(update_fields=['check_in_at', 'status'])
                    log_audit(
                        actor=request.user,
                        action='record.updated',
                        entity_type='record',
                        entity_id=record.id,
                        old_value=old_rec,
                        new_value=record_snapshot(record),
                        reason=reason,
                    )
            else:
                if record is not None and record.check_out_at is not None:
                    return Response(
                        {'detail': 'A check-out timestamp is already recorded; use PATCH /records/{id}/ to correct it.'},
                        status=status.HTTP_409_CONFLICT,
                    )
                if record is not None and record.check_in_at is not None and occurred_at <= record.check_in_at:
                    raise ValidationError({'occurred_at': 'check_out_at must be after check_in_at.'})

                if record is None:
                    on_leave = Leave.objects.filter(
                        employee=employee,
                        start_date__lte=session.date,
                        end_date__gte=session.date,
                    ).exists()
                    if on_leave:
                        new_status = Record.Status.ON_LEAVE
                    elif is_check_in_session_missed(in_session, now):
                        new_status = Record.Status.PRESENT
                    else:
                        new_status = Record.Status.ABSENT
                    record = Record.objects.create(
                        shift=shift,
                        date=session.date,
                        employee=employee,
                        status=new_status,
                        check_out_at=occurred_at,
                    )
                    log_audit(
                        actor=request.user,
                        action='record.created',
                        entity_type='record',
                        entity_id=record.id,
                        old_value=None,
                        new_value=record_snapshot(record),
                        reason=reason,
                    )
                else:
                    old_rec = record_snapshot(record)
                    record.check_out_at = occurred_at
                    record.save(update_fields=['check_out_at'])
                    log_audit(
                        actor=request.user,
                        action='record.updated',
                        entity_type='record',
                        entity_id=record.id,
                        old_value=old_rec,
                        new_value=record_snapshot(record),
                        reason=reason,
                    )

            event = AttendanceEvent.objects.create(
                session=session,
                employee=employee,
                type=session.type,
                method=AttendanceEvent.Method.MANUAL,
                created_by=request.user,
                occurred_at=occurred_at,
                received_at=now,
                reason=reason,
            )
            log_audit(
                actor=request.user,
                action='attendance_event.created',
                entity_type='attendance_event',
                entity_id=event.id,
                old_value=None,
                new_value=event_snapshot(event),
                reason=reason,
            )

        annotated_record = annotate_records(
            Record.objects.select_related('shift', 'employee').filter(pk=record.pk)
        ).get()
        event = AttendanceEvent.objects.select_related('employee').get(pk=event.pk)

        return Response(
            {
                'event': AttendanceEventSerializer(event).data,
                'record': RecordSerializer(annotated_record).data,
            },
            status=status.HTTP_201_CREATED,
        )


class RecordListView(APIView):
    """List daily attendance records with filters (HR, or scoped mgr)."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, (IsHR | IsShiftManager)]

    def get(self, request):
        """Return a paginated, filtered list of records scoped to caller role."""
        queryset = annotate_records(Record.objects.select_related('shift', 'employee').all())
        if request.user.role == User.Role.SHIFT_MANAGER:
            queryset = filter_records_for_manager(queryset, request.user)

        filter_date = None
        date_param = request.query_params.get('date')
        if date_param is not None:
            filter_date = _parse_date_param(date_param, 'date')
            queryset = queryset.filter(date=filter_date)

        employee_param = request.query_params.get('employee')
        if employee_param is not None:
            employee_uuid = _parse_uuid_str(request.query_params, 'employee')
            queryset = queryset.filter(employee_id=employee_uuid)

        shift_param = request.query_params.get('shift')
        if shift_param is not None:
            shift_uuid = _parse_uuid_str(request.query_params, 'shift')
            if request.user.role == User.Role.SHIFT_MANAGER:
                if filter_date is not None:
                    if not _manager_can_access(request.user, shift_uuid, filter_date):
                        return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
                elif not queryset.filter(shift_id=shift_uuid).exists():
                    return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
            queryset = queryset.filter(shift_id=shift_uuid)

        incomplete_param = request.query_params.get('incomplete')
        if incomplete_param is not None:
            normalized = incomplete_param.strip().lower()
            if normalized == 'true':
                queryset = queryset.filter(
                    (Q(check_in_at__isnull=False) & Q(check_out_at__isnull=True))
                    | (Q(check_in_at__isnull=True) & Q(check_out_at__isnull=False))
                )
            elif normalized == 'false':
                queryset = queryset.filter(
                    (Q(check_in_at__isnull=True) & Q(check_out_at__isnull=True))
                    | (Q(check_in_at__isnull=False) & Q(check_out_at__isnull=False))
                )
            else:
                raise ValidationError({'incomplete': 'Must be "true" or "false".'})

        is_manager_param = request.query_params.get('is_manager')
        if is_manager_param is not None:
            normalized = is_manager_param.strip().lower()
            if normalized == 'true':
                queryset = queryset.filter(employee__user__role=User.Role.SHIFT_MANAGER)
            elif normalized == 'false':
                queryset = queryset.exclude(employee__user__role=User.Role.SHIFT_MANAGER)
            else:
                raise ValidationError({'is_manager': 'Must be "true" or "false".'})

        paginator = StandardPageNumberPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        return paginator.get_paginated_response(RecordSerializer(page, many=True).data)


class RecordDetailView(APIView):
    """HR-only endpoint to correct an attendance record with a required reason."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, IsHR]

    def patch(self, request, pk):
        """Update record status and/or timestamps (lock order: employee -> record) and audit."""
        peek = get_object_or_404(Record.objects.only('id', 'employee_id'), pk=pk)

        with transaction.atomic():
            # Lock order: employee -> record.
            get_object_or_404(Employee.objects.select_for_update(), pk=peek.employee_id)
            record = get_object_or_404(
                Record.objects.select_for_update(of=('self',)).select_related('shift', 'employee'),
                pk=pk,
            )
            old_value = record_snapshot(record)
            serializer = RecordCorrectionSerializer(data=request.data, context={'record': record})
            serializer.is_valid(raise_exception=True)

            update_fields = []
            for field in ('status', 'check_in_at', 'check_out_at'):
                if field in serializer.validated_data:
                    setattr(record, field, serializer.validated_data[field])
                    update_fields.append(field)
            if update_fields:
                record.save(update_fields=update_fields)

            log_audit(
                actor=request.user,
                action='record.corrected',
                entity_type='record',
                entity_id=record.id,
                old_value=old_value,
                new_value=record_snapshot(record),
                reason=serializer.validated_data['reason'],
            )

        annotated_record = annotate_records(
            Record.objects.select_related('shift', 'employee').filter(pk=record.pk)
        ).get()
        return Response(RecordSerializer(annotated_record).data, status=status.HTTP_200_OK)


class DeviceScanRateThrottle(SimpleRateThrottle):
    """Rate-limit face scans per authenticated device ID."""

    scope = 'scan'

    def get_cache_key(self, request, view):
        """Return a cache key scoped strictly to the authenticated Device UUID."""
        if not isinstance(request.auth, Device):
            return None
        return self.cache_format % {'scope': self.scope, 'ident': str(request.auth.id)}


class ScanSubmitView(APIView):
    """Device-only endpoint accepting a face capture and recording check-in or check-out."""

    authentication_classes = [DeviceAuthentication]
    permission_classes = [IsAuthenticatedDevice]
    throttle_classes = [DeviceScanRateThrottle]
    parser_classes = [MultiPartParser, FormParser]

    def _build_flags(self, *, on_leave: bool, record: Record) -> list[str]:
        """Build response flags matching API contract (on_leave, incomplete)."""
        flags: list[str] = []
        if on_leave:
            flags.append('on_leave')
        if record.is_incomplete:
            flags.append('incomplete')
        return flags

    def _multiple_sessions_response(self) -> Response:
        """Return 409 notifying the tablet to request manual manager handling."""
        return Response(
            {
                'detail': 'multiple_open_sessions',
                'message': 'Multiple open sessions apply; please ask your shift manager to record this manually.',
            },
            status=status.HTTP_409_CONFLICT,
        )

    def post(self, request):
        """Match an uploaded face capture against open sessions in the device's department."""
        device: Device = request.auth
        open_sessions = list(
            Session.objects.select_related('shift')
            .filter(shift__department_id=device.department_id, status=Session.Status.OPEN)
            .order_by('opening_time', 'id')
        )
        if not open_sessions:
            return Response({'detail': 'no_open_session'}, status=status.HTTP_409_CONFLICT)

        image_file = request.FILES.get('image')
        if image_file is None:
            raise ValidationError({'image': 'An image file is required.'})

        try:
            image_bytes = validate_and_read_image(image_file)
            face_service = get_face_service()
        except ImageTooLargeError as exc:
            raise PayloadTooLargeError(str(exc)) from exc
        except InvalidImageError as exc:
            raise ValidationError({'image': str(exc)}) from exc
        except BiometricConfigError as exc:
            raise BiometricServiceUnavailableError(str(exc)) from exc

        probe_embedding, face_count = face_service.extract_embedding_with_count(image_bytes)
        if face_count == 0 or probe_embedding is None:
            return Response({'detail': 'no_face'}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
        if face_count > 1:
            return Response({'detail': 'multiple_faces'}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        candidates = build_scan_candidates(open_sessions)
        if not candidates:
            return Response({'detail': 'not_recognized'}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        matched_employee_id = match_probe_embedding(
            probe_embedding,
            candidates.keys(),
            face_service,
            threshold=settings.FACE_MATCH_THRESHOLD,
            min_gap=settings.FACE_MATCH_MIN_GAP,
        )
        if matched_employee_id is None:
            return Response({'detail': 'not_recognized'}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        matched_sessions = candidates[matched_employee_id]
        if len(matched_sessions) > 1:
            return self._multiple_sessions_response()
        target_session = matched_sessions[0]
        now = timezone.now()

        with transaction.atomic():
            # Global lock order: employee -> shift -> session -> record.
            employee = Employee.objects.select_for_update().filter(pk=matched_employee_id).first()
            shift = Shift.objects.select_for_update(of=('self',)).order_by().filter(pk=target_session.shift_id).first()
            session = Session.objects.select_for_update(of=('self',)).order_by().filter(pk=target_session.pk).first()

            if employee is None or shift is None or session is None:
                return Response({'detail': 'not_recognized'}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
            if session.status != Session.Status.OPEN:
                return Response({'detail': 'no_open_session'}, status=status.HTTP_409_CONFLICT)
            if employee.deactivated_at is not None and org_date(employee.deactivated_at) <= session.date:
                return Response({'detail': 'not_recognized'}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

            current_open_sessions = get_open_sessions_for_employee(device.department_id, employee.id)
            if len(current_open_sessions) > 1:
                return self._multiple_sessions_response()
            if not current_open_sessions or current_open_sessions[0].pk != session.pk:
                return Response({'detail': 'no_open_session'}, status=status.HTTP_409_CONFLICT)

            record = (
                Record.objects.select_for_update(of=('self',))
                .order_by()
                .filter(employee=employee, shift=shift, date=session.date)
                .first()
            )
            on_leave = Leave.objects.filter(
                employee=employee,
                start_date__lte=session.date,
                end_date__gte=session.date,
            ).exists()

            if session.type == Session.Type.IN:
                if record is not None and record.check_in_at is not None:
                    return Response(
                        {
                            'result': 'already_recorded',
                            'employee_name': f'{employee.name} {employee.last_name}',
                            'type': session.type,
                            'time': format_org_timestamp(record.check_in_at),
                            'flags': self._build_flags(on_leave=on_leave, record=record),
                        },
                        status=status.HTTP_200_OK,
                    )
                if record is not None and record.check_out_at is not None and now >= record.check_out_at:
                    return Response(
                        {'detail': 'check_in_after_check_out'},
                        status=status.HTTP_409_CONFLICT,
                    )

                new_status = calculate_check_in_status(shift, session.date, now)
                if record is None:
                    record = Record.objects.create(
                        shift=shift,
                        date=session.date,
                        employee=employee,
                        status=new_status,
                        check_in_at=now,
                    )
                else:
                    record.check_in_at = now
                    record.status = new_status
                    record.save(update_fields=['check_in_at', 'status'])
                recorded_time = now
            else:
                if record is not None and record.check_out_at is not None:
                    return Response(
                        {
                            'result': 'already_recorded',
                            'employee_name': f'{employee.name} {employee.last_name}',
                            'type': session.type,
                            'time': format_org_timestamp(record.check_out_at),
                            'flags': self._build_flags(on_leave=on_leave, record=record),
                        },
                        status=status.HTTP_200_OK,
                    )
                if record is not None and record.check_in_at is not None and now <= record.check_in_at:
                    return Response(
                        {'detail': 'check_out_before_check_in'},
                        status=status.HTTP_409_CONFLICT,
                    )

                if record is None:
                    in_session = Session.objects.filter(
                        shift=shift,
                        date=session.date,
                        type=Session.Type.IN,
                    ).first()
                    if on_leave:
                        new_status = Record.Status.ON_LEAVE
                    elif is_check_in_session_missed(in_session, now):
                        new_status = Record.Status.PRESENT
                    else:
                        new_status = Record.Status.ABSENT
                    record = Record.objects.create(
                        shift=shift,
                        date=session.date,
                        employee=employee,
                        status=new_status,
                        check_out_at=now,
                    )
                else:
                    record.check_out_at = now
                    record.save(update_fields=['check_out_at'])
                recorded_time = now

            AttendanceEvent.objects.create(
                session=session,
                employee=employee,
                type=session.type,
                method=AttendanceEvent.Method.FACE,
                device=device,
                created_by=None,
                occurred_at=now,
                received_at=now,
                reason=None,
            )

        return Response(
            {
                'result': 'recorded',
                'employee_name': f'{employee.name} {employee.last_name}',
                'type': session.type,
                'time': format_org_timestamp(recorded_time),
                'flags': self._build_flags(on_leave=on_leave, record=record),
            },
            status=status.HTTP_200_OK,
        )


MAX_REPORT_RANGE_DAYS = 365  # 366 inclusive days (supports leap years)
_CSV_FORMULA_PREFIXES = ('=', '+', '-', '@', '\t', '\r')


class _CSVStreamBuffer:
    """Minimal write-through buffer adapter for streaming csv.writer output."""

    def write(self, value: str) -> str:
        """Return each formatted CSV row immediately."""
        return value


def _csv_safe(value) -> str:
    """Convert value to text and neutralize spreadsheet formula injection prefixes."""
    if value is None:
        return ''
    text = str(value)
    if text.startswith(_CSV_FORMULA_PREFIXES):
        return f"'{text}"
    return text


class AttendanceCSVReportView(APIView):
    """Stream attendance records as CSV for HR (all) or shift managers (own managed sessions)."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, (IsHR | IsShiftManager)]

    def get(self, request):
        """Validate date range/department filters and stream formula-safe CSV rows."""
        start_raw = request.query_params.get('start_date')
        end_raw = request.query_params.get('end_date')
        if not start_raw or not end_raw:
            raise ValidationError({'detail': 'Both start_date and end_date are required.'})

        start_date = _parse_date_param(start_raw, 'start_date')
        end_date = _parse_date_param(end_raw, 'end_date')
        if end_date < start_date:
            raise ValidationError({'end_date': 'end_date cannot be before start_date.'})
        if (end_date - start_date).days > MAX_REPORT_RANGE_DAYS:
            raise ValidationError({'end_date': 'Date range cannot exceed 366 days.'})

        queryset = annotate_records(
            Record.objects.select_related('shift__department', 'employee')
            .filter(date__gte=start_date, date__lte=end_date)
        )
        if request.user.role == User.Role.SHIFT_MANAGER:
            queryset = filter_records_for_manager(queryset, request.user)

        dept_param = request.query_params.get('department')
        if dept_param is not None:
            dept_uuid = _parse_uuid_str(request.query_params, 'department')
            queryset = queryset.filter(shift__department_id=dept_uuid)

        queryset = queryset.order_by('date', 'shift__department__name', 'shift__name', 'employee__name', 'employee__last_name', 'id')

        header = [
            'date',
            'department',
            'shift',
            'employee_name',
            'employee_last_name',
            'status',
            'check_in_at',
            'check_out_at',
            'is_incomplete',
            'on_leave_conflict',
            'is_manager',
        ]

        def row_generator():
            """Yield CSV header and one escaped row per attendance record."""
            writer = csv.writer(_CSVStreamBuffer())
            yield writer.writerow(header)
            for record in queryset.iterator():
                on_leave_conflict = bool(
                    record.has_leave and record.status in (Record.Status.PRESENT, Record.Status.LATE)
                )
                yield writer.writerow([
                    _csv_safe(record.date.isoformat()),
                    _csv_safe(record.shift.department.name),
                    _csv_safe(record.shift.name),
                    _csv_safe(record.employee.name),
                    _csv_safe(record.employee.last_name),
                    _csv_safe(record.status),
                    _csv_safe(format_org_timestamp(record.check_in_at) if record.check_in_at else ''),
                    _csv_safe(format_org_timestamp(record.check_out_at) if record.check_out_at else ''),
                    _csv_safe(str(record.is_incomplete).lower()),
                    _csv_safe(str(on_leave_conflict).lower()),
                    _csv_safe(str(bool(record.is_manager_flag)).lower()),
                ])

        filename = f'attendance_{start_date.isoformat()}_{end_date.isoformat()}.csv'
        response = StreamingHttpResponse(row_generator(), content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response
