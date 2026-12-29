"""Domain helpers for organization dates, shift timing validation, and manager scoping."""

from datetime import date, time
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import Q, QuerySet
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .models import ManagerSubstitution, Shift, ShiftAssignment

MINUTES_PER_DAY = 24 * 60


def org_today() -> date:
    """Return today's date in the configured organization time zone."""
    tz = ZoneInfo(settings.ORG_TIME_ZONE)
    return timezone.now().astimezone(tz).date()


def managed_shifts_for(user, on_date: date | None = None) -> QuerySet[Shift]:
    """Return shifts managed by user on on_date (defaults to org_today()).

    A regular manager loses access to any shift covered by an active substitution
    on on_date, and a substitute gains access for the inclusive substitution range.
    """
    target_date = on_date or org_today()
    active_subs = ManagerSubstitution.objects.filter(
        start_date__lte=target_date,
        end_date__gte=target_date,
    )
    substituted_shift_ids = active_subs.values('shift_id')
    sub_for_user_shift_ids = active_subs.filter(substitute=user).values('shift_id')
    return Shift.objects.filter(
        (Q(manager=user) & ~Q(id__in=substituted_shift_ids))
        | Q(id__in=sub_for_user_shift_ids)
    ).distinct()


def active_or_future_assignments(on_date: date | None = None) -> QuerySet[ShiftAssignment]:
    """Return shift assignments that have not ended before on_date."""
    today = on_date or org_today()
    return ShiftAssignment.objects.filter(Q(end_date__isnull=True) | Q(end_date__gte=today))


def active_or_future_substitutions(user, on_date: date | None = None) -> QuerySet[ManagerSubstitution]:
    """Return manager substitutions for user that have not ended before on_date."""
    today = on_date or org_today()
    return ManagerSubstitution.objects.filter(substitute=user, end_date__gte=today)


def _to_minutes(value: time) -> int:
    """Convert a time-of-day into minutes since midnight."""
    return value.hour * 60 + value.minute


def _min_consecutive_gap_days(working_days: list[int]) -> int:
    """Return the smallest circular gap in days between working days (1..7)."""
    sorted_days = sorted(set(working_days))
    if len(sorted_days) == 1:
        return 7
    gaps = [
        (sorted_days[(i + 1) % len(sorted_days)] - sorted_days[i]) % 7 or 7
        for i in range(len(sorted_days))
    ]
    return min(gaps)


def validate_shift_timing(
    *,
    start_time: time,
    end_time: time,
    working_days: list[int],
    grace_period: int,
    check_in_opens_before: int,
    check_out_opens_after: int,
    session_duration: int,
) -> None:
    """Validate shift schedule, grace period window, and in/out session non-overlap."""
    errors: dict[str, str] = {}

    if start_time == end_time:
        errors['end_time'] = 'end_time cannot be equal to start_time.'

    if not working_days:
        errors['working_days'] = 'working_days cannot be empty.'
    elif any(not isinstance(day, int) or isinstance(day, bool) or day < 1 or day > 7 for day in working_days):
        errors['working_days'] = 'working_days must contain ISO weekday integers from 1 (Monday) to 7 (Sunday).'
    elif len(working_days) != len(set(working_days)):
        errors['working_days'] = 'working_days cannot contain duplicates.'

    if check_in_opens_before < 0:
        errors['check_in_opens_before'] = 'Must be 0 or greater.'
    if check_out_opens_after < 0:
        errors['check_out_opens_after'] = 'Must be 0 or greater.'
    if session_duration <= 0:
        errors['session_duration'] = 'Must be greater than 0.'
    if grace_period < 0:
        errors['grace_period'] = 'Must be 0 or greater.'

    open_after_start = session_duration - check_in_opens_before
    if grace_period >= open_after_start:
        errors['grace_period'] = (
            'grace_period must be shorter than the time the check-in session stays open '
            f'after shift start ({open_after_start} minutes).'
        )

    if errors:
        raise ValidationError(errors)

    start_min = _to_minutes(start_time)
    end_min = _to_minutes(end_time)
    shift_length = end_min - start_min if end_min > start_min else (MINUTES_PER_DAY - start_min) + end_min

    in_close = -check_in_opens_before + session_duration
    out_open = shift_length + check_out_opens_after
    if in_close >= out_open:
        raise ValidationError(
            {'session_duration': 'Check-in and check-out sessions cannot overlap.'}
        )

    min_gap_days = _min_consecutive_gap_days(working_days)
    out_close = out_open + session_duration
    next_in_open = min_gap_days * MINUTES_PER_DAY - check_in_opens_before
    if out_close >= next_in_open:
        raise ValidationError(
            {'session_duration': 'Check-out session overlaps the next working day\'s check-in session.'}
        )


def is_exclusion_violation(exc: Exception) -> bool:
    """Return True when a DB IntegrityError is a PostgreSQL exclusion violation (23P01)."""
    cause = getattr(exc, '__cause__', None)
    return getattr(cause, 'sqlstate', None) == '23P01'
