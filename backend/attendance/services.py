"""Domain services for session scheduling, lifecycle transitions, and absence processing."""

import logging
from datetime import date, datetime, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.db.models import BooleanField, Case, Exists, OuterRef, Q, QuerySet, Value, When
from django.utils import timezone

from accounts.models import Employee, User
from audit.services import log_audit
from biometrics.models import Biometrics
from leaves.models import Leave
from shifts.models import ManagerSubstitution, Shift, ShiftAssignment

from .models import Record, Session

logger = logging.getLogger(__name__)


class LeaveSessionLockedError(Exception):
    """Raised when a shift manager edits leave affecting an approved or finalized check-in session."""


def org_date(moment: datetime) -> date:
    """Return the calendar date of moment in the configured organization time zone."""
    tz = ZoneInfo(settings.ORG_TIME_ZONE)
    return moment.astimezone(tz).date()


def format_org_timestamp(moment: datetime) -> str:
    """Format a UTC timestamp as an ISO-8601 string in ORG_TIME_ZONE."""
    return moment.astimezone(ZoneInfo(settings.ORG_TIME_ZONE)).isoformat()


def get_open_sessions_for_employee(department_id, employee_id) -> list[Session]:
    """Return open sessions in department_id whose shift covers employee_id on session.date."""
    open_sessions = list(
        Session.objects.select_related('shift')
        .filter(shift__department_id=department_id, status=Session.Status.OPEN)
        .order_by('opening_time', 'id')
    )
    matched: list[Session] = []
    for session in open_sessions:
        assigned = (
            ShiftAssignment.objects.filter(
                employee_id=employee_id,
                shift_id=session.shift_id,
                start_date__lte=session.date,
            )
            .filter(Q(end_date__isnull=True) | Q(end_date__gte=session.date))
            .exists()
        )
        if assigned:
            matched.append(session)
    return matched


def build_scan_candidates(open_sessions: list[Session]) -> dict:
    """Map eligible active enrolled employee_id -> list of open Session rows they belong to."""
    candidate_sessions: dict = {}
    for session in open_sessions:
        assignments = (
            ShiftAssignment.objects.select_related('employee')
            .filter(shift_id=session.shift_id, start_date__lte=session.date)
            .filter(Q(end_date__isnull=True) | Q(end_date__gte=session.date))
        )
        for assignment in assignments:
            employee = assignment.employee
            if employee.deactivated_at is not None and org_date(employee.deactivated_at) <= session.date:
                continue
            candidate_sessions.setdefault(employee.id, []).append(session)

    if not candidate_sessions:
        return {}

    enrolled_ids = set(
        Biometrics.objects.filter(employee_id__in=candidate_sessions.keys())
        .values_list('employee_id', flat=True)
    )
    return {emp_id: sessions for emp_id, sessions in candidate_sessions.items() if emp_id in enrolled_ids}


def match_probe_embedding(
    probe_embedding,
    candidate_employee_ids,
    face_service,
    *,
    threshold: float,
    min_gap: float,
):
    """Return the matched employee_id if best score >= threshold and clears second-best by min_gap."""
    biometrics_rows = Biometrics.objects.filter(employee_id__in=candidate_employee_ids).only(
        'employee_id', 'encrypted_data'
    )
    scores: list[tuple[float, object]] = []
    for row in biometrics_rows:
        try:
            stored_embedding = face_service.decrypt_embedding(bytes(row.encrypted_data))
            _, similarity = face_service.match(probe_embedding, stored_embedding, threshold=threshold)
        except Exception as exc:
            logger.warning(
                'Skipping biometric candidate %s during scan match (%s).',
                row.employee_id,
                type(exc).__name__,
            )
            continue
        scores.append((float(similarity), row.employee_id))

    if not scores:
        return None

    scores.sort(key=lambda item: item[0], reverse=True)
    best_score, best_employee_id = scores[0]
    if best_score < threshold:
        return None
    if len(scores) >= 2 and (best_score - scores[1][0]) < min_gap:
        return None
    return best_employee_id


def calculate_session_windows(
    shift: Shift,
    shift_date: date,
) -> tuple[tuple[datetime, datetime], tuple[datetime, datetime]]:
    """Return ((in_open, in_close), (out_open, out_close)) in UTC for shift_date.

    shift_date is always the day the shift starts in ORG_TIME_ZONE. Night shifts
    (end_time < start_time) place check-out on shift_date + 1 day even if that
    day is not listed in shift.working_days.
    """
    tz = ZoneInfo(settings.ORG_TIME_ZONE)
    start_local = datetime.combine(shift_date, shift.start_time, tzinfo=tz)
    end_date = shift_date + timedelta(days=1) if shift.end_time < shift.start_time else shift_date
    end_local = datetime.combine(end_date, shift.end_time, tzinfo=tz)

    in_open = start_local.astimezone(dt_timezone.utc) - timedelta(minutes=shift.check_in_opens_before)
    in_close = in_open + timedelta(minutes=shift.session_duration)
    out_open = end_local.astimezone(dt_timezone.utc) + timedelta(minutes=shift.check_out_opens_after)
    out_close = out_open + timedelta(minutes=shift.session_duration)
    return (in_open, in_close), (out_open, out_close)


def is_check_in_session_missed(in_session: Session | None, now: datetime) -> bool:
    """Return True when the check-in session does not exist or never opened before close_time."""
    return in_session is None or (in_session.opened_at is None and in_session.close_time <= now)


def _subtract_date_range(
    source: tuple[date, date],
    excluded: tuple[date, date] | None,
) -> list[tuple[date, date]]:
    """Return inclusive date sub-ranges in source that are not covered by excluded."""
    a_start, a_end = source
    if excluded is None:
        return [(a_start, a_end)]
    b_start, b_end = excluded
    if b_end < a_start or b_start > a_end:
        return [(a_start, a_end)]

    parts: list[tuple[date, date]] = []
    if a_start < b_start:
        parts.append((a_start, b_start - timedelta(days=1)))
    if b_end < a_end:
        parts.append((b_end + timedelta(days=1), a_end))
    return parts


def _date_in_ranges(value: date, ranges: list[tuple[date, date]]) -> bool:
    """Return True if value falls within any inclusive (start, end) tuple in ranges."""
    return any(start <= value <= end for start, end in ranges)


def _ranges_q(field_name: str, ranges: list[tuple[date, date]]) -> Q:
    """Build an OR Q filter matching field_name inside any inclusive date range."""
    query = Q()
    for start, end in ranges:
        query |= Q(**{f'{field_name}__gte': start, f'{field_name}__lte': end})
    return query


def sync_attendance_records_for_leave(
    *,
    employee: Employee,
    old_range: tuple[date, date] | None,
    new_range: tuple[date, date] | None,
    actor: User,
    reason: str,
    now: datetime | None = None,
) -> None:
    """Reconcile attendance records for added/removed leave dates inside an open transaction.

    Callers must already hold SELECT ... FOR UPDATE on employee. Locks affected
    check-in Session rows and Record rows in ascending id order (matching global
    lock order employee -> user -> shift -> session -> record).

    - Rejects shift managers (LeaveSessionLockedError) if any added or removed date
      has an approved or finalized_unreviewed check-in session. Reason-only edits
      (empty symmetric difference) are allowed.
    - Newly covered dates switch only absent -> on_leave.
    - Removed dates switch only on_leave -> present (when check_out_at is set and
      the day's check-in session was missed/missing) or absent, keeping check_out_at.
    - present and late records are never modified.
    """
    added_ranges = [] if new_range is None else _subtract_date_range(new_range, old_range)
    removed_ranges = [] if old_range is None else _subtract_date_range(old_range, new_range)
    all_changed_ranges = added_ranges + removed_ranges
    if not all_changed_ranges:
        return

    current = now or timezone.now()

    session_filter = Q()
    for assignment in ShiftAssignment.objects.filter(employee=employee):
        for r_start, r_end in all_changed_ranges:
            ov_start = max(r_start, assignment.start_date)
            ov_end = min(r_end, assignment.end_date) if assignment.end_date is not None else r_end
            if ov_start <= ov_end:
                session_filter |= Q(shift_id=assignment.shift_id, date__gte=ov_start, date__lte=ov_end)

    existing_record_pairs = list(
        Record.objects.filter(employee=employee)
        .filter(_ranges_q('date', all_changed_ranges))
        .values_list('shift_id', 'date')
    )
    for shift_id, rec_date in existing_record_pairs:
        session_filter |= Q(shift_id=shift_id, date=rec_date)

    locked_in_sessions: list[Session] = []
    if session_filter:
        locked_in_sessions = list(
            Session.objects.select_for_update()
            .filter(type=Session.Type.IN)
            .filter(session_filter)
            .order_by('id')
        )

    if actor.role == User.Role.SHIFT_MANAGER:
        if any(
            s.status in (Session.Status.APPROVED, Session.Status.FINALIZED_UNREVIEWED)
            for s in locked_in_sessions
        ):
            raise LeaveSessionLockedError(
                'Shift managers cannot change leave after the check-in session is approved or finalized.'
            )

    in_sessions_by_key = {(s.shift_id, s.date): s for s in locked_in_sessions}

    locked_records = list(
        Record.objects.select_for_update()
        .filter(employee=employee)
        .filter(_ranges_q('date', all_changed_ranges))
        .order_by('id')
    )
    for record in locked_records:
        new_status = None
        if _date_in_ranges(record.date, added_ranges):
            if record.status == Record.Status.ABSENT:
                new_status = Record.Status.ON_LEAVE
        elif _date_in_ranges(record.date, removed_ranges):
            if record.status == Record.Status.ON_LEAVE:
                in_session = in_sessions_by_key.get((record.shift_id, record.date))
                if record.check_out_at is not None and is_check_in_session_missed(in_session, current):
                    new_status = Record.Status.PRESENT
                else:
                    new_status = Record.Status.ABSENT

        if new_status is not None and new_status != record.status:
            old_value = _record_snapshot(record)
            record.status = new_status
            record.save(update_fields=['status'])
            log_audit(
                actor=actor,
                action='record.updated',
                entity_type='record',
                entity_id=record.id,
                old_value=old_value,
                new_value=_record_snapshot(record),
                reason=reason,
            )


def calculate_check_in_status(shift: Shift, shift_date: date, occurred_at: datetime) -> str:
    """Return 'present' if occurred_at <= start_time + grace_period in ORG_TIME_ZONE, else 'late'."""
    tz = ZoneInfo(settings.ORG_TIME_ZONE)
    start_local = datetime.combine(shift_date, shift.start_time, tzinfo=tz)
    deadline_utc = start_local.astimezone(dt_timezone.utc) + timedelta(minutes=shift.grace_period)
    return Record.Status.PRESENT if occurred_at <= deadline_utc else Record.Status.LATE


def filter_sessions_for_manager(queryset: QuerySet[Session], user: User) -> QuerySet[Session]:
    """Filter Session queryset to sessions managed by user on session.date (including substitutions)."""
    active_sub = ManagerSubstitution.objects.filter(
        shift_id=OuterRef('shift_id'),
        start_date__lte=OuterRef('date'),
        end_date__gte=OuterRef('date'),
    )
    sub_for_user = active_sub.filter(substitute=user)
    return queryset.filter(
        (Q(shift__manager=user) & ~Exists(active_sub)) | Exists(sub_for_user)
    )


def filter_records_for_manager(queryset: QuerySet[Record], user: User) -> QuerySet[Record]:
    """Filter Record queryset to records whose (shift, date) is managed by user (including substitutions)."""
    active_sub = ManagerSubstitution.objects.filter(
        shift_id=OuterRef('shift_id'),
        start_date__lte=OuterRef('date'),
        end_date__gte=OuterRef('date'),
    )
    sub_for_user = active_sub.filter(substitute=user)
    return queryset.filter(
        (Q(shift__manager=user) & ~Exists(active_sub)) | Exists(sub_for_user)
    )


def annotate_records(queryset: QuerySet[Record]) -> QuerySet[Record]:
    """Annotate Record rows with derived on_leave_conflict and is_manager booleans."""
    leave_exists = Leave.objects.filter(
        employee_id=OuterRef('employee_id'),
        start_date__lte=OuterRef('date'),
        end_date__gte=OuterRef('date'),
    )
    return queryset.annotate(
        has_leave=Exists(leave_exists),
        is_manager_flag=Case(
            When(employee__user__role=User.Role.SHIFT_MANAGER, then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        ),
    )


def session_overlaps_sibling(
    shift: Shift,
    opening_time: datetime,
    close_time: datetime,
    *,
    exclude_session_id=None,
) -> bool:
    """Return True if [opening_time, close_time) overlaps any other session of shift."""
    qs = Session.objects.filter(
        shift=shift,
        opening_time__lt=close_time,
        close_time__gt=opening_time,
    )
    if exclude_session_id is not None:
        qs = qs.exclude(pk=exclude_session_id)
    return qs.exists()


def _session_snapshot(session: Session) -> dict:
    """Return a JSON-serializable snapshot of a session for audit logs."""
    return {
        'shift_id': str(session.shift_id),
        'date': session.date.isoformat(),
        'type': session.type,
        'opening_time': session.opening_time.isoformat(),
        'close_time': session.close_time.isoformat(),
        'opened_at': session.opened_at.isoformat() if session.opened_at else None,
        'closed_at': session.closed_at.isoformat() if session.closed_at else None,
        'pending_review_at': session.pending_review_at.isoformat() if session.pending_review_at else None,
        'approved_by_id': str(session.approved_by_id) if session.approved_by_id else None,
        'approved_at': session.approved_at.isoformat() if session.approved_at else None,
        'status': session.status,
    }


def _record_snapshot(record: Record) -> dict:
    """Return a JSON-serializable snapshot of an attendance record for audit logs."""
    return {
        'shift_id': str(record.shift_id),
        'date': record.date.isoformat(),
        'employee_id': str(record.employee_id),
        'status': record.status,
        'check_in_at': record.check_in_at.isoformat() if record.check_in_at else None,
        'check_out_at': record.check_out_at.isoformat() if record.check_out_at else None,
    }


def _log_worker_audit(
    *,
    action: str,
    entity_type: str,
    entity_id,
    old_value: dict | None,
    new_value: dict | None,
    detail: str,
) -> None:
    """Write an audit entry performed by the background worker (actor=None, no human)."""
    log_audit(
        actor=None,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        old_value=old_value,
        new_value=new_value,
        reason=f'worker: {detail}',
    )


def create_sessions_for_window(now: datetime | None = None) -> int:
    """Create missing upcoming scheduled sessions for today and the next 2 days.

    Skips any session window whose opening_time has already passed. Idempotent:
    rerunning creates no duplicates thanks to unique (shift, date, type).
    """
    current = now or timezone.now()
    today = org_date(current)
    target_dates = [today + timedelta(days=offset) for offset in range(3)]
    created_count = 0

    for shift in Shift.objects.all():
        for target_date in target_dates:
            if target_date.isoweekday() not in shift.working_days:
                continue
            (in_open, in_close), (out_open, out_close) = calculate_session_windows(shift, target_date)
            for session_type, opening_time, close_time in (
                (Session.Type.IN, in_open, in_close),
                (Session.Type.OUT, out_open, out_close),
            ):
                if opening_time <= current:
                    continue
                with transaction.atomic():
                    session, created = Session.objects.get_or_create(
                        shift=shift,
                        date=target_date,
                        type=session_type,
                        defaults={
                            'opening_time': opening_time,
                            'close_time': close_time,
                            'status': Session.Status.SCHEDULED,
                        },
                    )
                    if created:
                        created_count += 1
                        _log_worker_audit(
                            action='session.created',
                            entity_type='session',
                            entity_id=session.id,
                            old_value=None,
                            new_value=_session_snapshot(session),
                            detail='scheduled session created',
                        )

    return created_count


def open_session(session_id, now: datetime | None = None) -> bool:
    """Lock session and transition scheduled -> open if due and not yet past close_time."""
    current = now or timezone.now()
    with transaction.atomic():
        session = Session.objects.select_for_update(of=('self',)).order_by().filter(pk=session_id).first()
        if (
            session is None
            or session.status != Session.Status.SCHEDULED
            or session.opening_time > current
            or session.close_time <= current
        ):
            return False

        old_value = _session_snapshot(session)
        session.status = Session.Status.OPEN
        session.opened_at = current
        session.save(update_fields=['status', 'opened_at'])
        _log_worker_audit(
            action='session.opened',
            entity_type='session',
            entity_id=session.id,
            old_value=old_value,
            new_value=_session_snapshot(session),
            detail='session opened on schedule',
        )
    return True


def close_session(session_id, now: datetime | None = None, *, enqueue_absences=None) -> bool:
    """Lock session and close it if open and past close_time.

    Check-in sessions move to closed and enqueue absence processing on commit.
    Check-out sessions move directly to pending_review (incomplete is derived
    on Record whenever check_in_at is set without check_out_at).
    """
    current = now or timezone.now()
    with transaction.atomic():
        session = Session.objects.select_for_update(of=('self',)).order_by().filter(pk=session_id).first()
        if (
            session is None
            or session.status != Session.Status.OPEN
            or session.close_time > current
        ):
            return False

        old_value = _session_snapshot(session)
        session.closed_at = current
        if session.type == Session.Type.IN:
            session.status = Session.Status.CLOSED
            session.save(update_fields=['status', 'closed_at'])
            _log_worker_audit(
                action='session.closed',
                entity_type='session',
                entity_id=session.id,
                old_value=old_value,
                new_value=_session_snapshot(session),
                detail='check-in session closed on schedule',
            )
            if enqueue_absences is not None:
                sid = str(session.id)
                transaction.on_commit(lambda sid=sid: enqueue_absences(sid))
        else:
            session.status = Session.Status.PENDING_REVIEW
            session.pending_review_at = current
            session.save(update_fields=['status', 'closed_at', 'pending_review_at'])
            _log_worker_audit(
                action='session.pending_review',
                entity_type='session',
                entity_id=session.id,
                old_value=old_value,
                new_value=_session_snapshot(session),
                detail='check-out session closed and sent for review',
            )
    return True


def mark_session_missed(session_id, now: datetime | None = None) -> bool:
    """Lock session and send a never-opened past-due session to pending_review without absences."""
    current = now or timezone.now()
    with transaction.atomic():
        session = Session.objects.select_for_update(of=('self',)).order_by().filter(pk=session_id).first()
        if (
            session is None
            or session.status != Session.Status.SCHEDULED
            or session.opened_at is not None
            or session.close_time > current
        ):
            return False

        old_value = _session_snapshot(session)
        session.status = Session.Status.PENDING_REVIEW
        session.pending_review_at = current
        session.save(update_fields=['status', 'pending_review_at'])
        _log_worker_audit(
            action='session.missed',
            entity_type='session',
            entity_id=session.id,
            old_value=old_value,
            new_value=_session_snapshot(session),
            detail='session missed without opening; no automatic absences created',
        )
    return True


def process_check_in_absences(session_id, now: datetime | None = None) -> int:
    """Create absent/on_leave records for missing expected employees and send session to review.

    Follows global lock order employee (sorted by id) -> session before reading
    leave or writing records. Retries if a new assignment appears between peek
    and lock, skips employees deactivated on or before session.date, never
    overwrites existing records, and transitions to pending_review atomically.
    """
    current = now or timezone.now()
    created_count = 0

    while True:
        peek = (
            Session.objects.filter(pk=session_id)
            .only('id', 'shift_id', 'date', 'type', 'status')
            .first()
        )
        if peek is None or peek.type != Session.Type.IN or peek.status != Session.Status.CLOSED:
            return 0

        candidate_employee_ids = sorted(
            ShiftAssignment.objects.filter(shift_id=peek.shift_id, start_date__lte=peek.date)
            .filter(Q(end_date__isnull=True) | Q(end_date__gte=peek.date))
            .values_list('employee_id', flat=True)
            .distinct()
        )

        with transaction.atomic():
            # Lock order: employee (ascending id) -> session.
            locked_employees = {
                emp.id: emp
                for emp in Employee.objects.select_for_update()
                .filter(id__in=candidate_employee_ids)
                .order_by('id')
            }
            session = Session.objects.select_for_update(of=('self',)).order_by().filter(pk=session_id).first()
            if (
                session is None
                or session.type != Session.Type.IN
                or session.status != Session.Status.CLOSED
            ):
                return 0

            current_employee_ids = sorted(
                ShiftAssignment.objects.filter(shift_id=session.shift_id, start_date__lte=session.date)
                .filter(Q(end_date__isnull=True) | Q(end_date__gte=session.date))
                .values_list('employee_id', flat=True)
                .distinct()
            )
            if set(current_employee_ids) - set(locked_employees.keys()):
                continue

            expected_employee_ids = [
                emp_id
                for emp_id in current_employee_ids
                if locked_employees[emp_id].deactivated_at is None
                or org_date(locked_employees[emp_id].deactivated_at) > session.date
            ]

            on_leave_ids = set(
                Leave.objects.filter(
                    employee_id__in=expected_employee_ids,
                    start_date__lte=session.date,
                    end_date__gte=session.date,
                ).values_list('employee_id', flat=True)
            )

            for emp_id in expected_employee_ids:
                rec_status = Record.Status.ON_LEAVE if emp_id in on_leave_ids else Record.Status.ABSENT
                record, created = Record.objects.get_or_create(
                    employee_id=emp_id,
                    shift_id=session.shift_id,
                    date=session.date,
                    defaults={'status': rec_status},
                )
                if created:
                    created_count += 1
                    _log_worker_audit(
                        action='record.created',
                        entity_type='record',
                        entity_id=record.id,
                        old_value=None,
                        new_value=_record_snapshot(record),
                        detail=f'auto-marked {rec_status} on check-in close',
                    )

            old_value = _session_snapshot(session)
            session.status = Session.Status.PENDING_REVIEW
            session.pending_review_at = current
            session.save(update_fields=['status', 'pending_review_at'])
            _log_worker_audit(
                action='session.pending_review',
                entity_type='session',
                entity_id=session.id,
                old_value=old_value,
                new_value=_session_snapshot(session),
                detail=f'absence processing completed ({created_count} records created)',
            )
            return created_count


def finalize_session(session_id, now: datetime | None = None) -> bool:
    """Lock session and finalize pending_review -> finalized_unreviewed after 48 hours."""
    current = now or timezone.now()
    cutoff = current - timedelta(hours=48)
    with transaction.atomic():
        session = Session.objects.select_for_update(of=('self',)).order_by().filter(pk=session_id).first()
        if (
            session is None
            or session.status != Session.Status.PENDING_REVIEW
            or session.pending_review_at is None
            or session.pending_review_at > cutoff
        ):
            return False

        old_value = _session_snapshot(session)
        session.status = Session.Status.FINALIZED_UNREVIEWED
        session.save(update_fields=['status'])
        _log_worker_audit(
            action='session.finalized_unreviewed',
            entity_type='session',
            entity_id=session.id,
            old_value=old_value,
            new_value=_session_snapshot(session),
            detail='finalized after 48 hours without review',
        )
    return True


def event_snapshot(event) -> dict:
    """Return a JSON-serializable snapshot of an attendance event for audit logs."""
    return {
        'session_id': str(event.session_id),
        'employee_id': str(event.employee_id),
        'type': event.type,
        'method': event.method,
        'device_id': str(event.device_id) if event.device_id else None,
        'created_by_id': str(event.created_by_id) if event.created_by_id else None,
        'occurred_at': event.occurred_at.isoformat(),
        'received_at': event.received_at.isoformat(),
        'reason': event.reason,
    }


def session_snapshot(session: Session) -> dict:
    """Public wrapper returning a JSON-serializable snapshot of a session."""
    return _session_snapshot(session)


def record_snapshot(record: Record) -> dict:
    """Public wrapper returning a JSON-serializable snapshot of a record."""
    return _record_snapshot(record)
