"""Celery tasks for session creation, lifecycle ticks, absence marking, and finalization."""

from datetime import timedelta

from celery import shared_task
from django.utils import timezone

from .models import Session
from .services import (
    close_session,
    create_sessions_for_window,
    finalize_session,
    mark_session_missed,
    open_session,
    process_check_in_absences,
)


@shared_task
def create_upcoming_sessions() -> int:
    """Hourly task creating missing scheduled sessions for today and the next 2 days."""
    return create_sessions_for_window()


@shared_task(
    acks_late=True,
    reject_on_worker_lost=True,
    autoretry_for=(Exception,),
    retry_backoff=True,
    max_retries=3,
)
def mark_check_in_absences(session_id: str) -> int:
    """Idempotent task marking missing expected employees absent or on leave for a check-in session."""
    return process_check_in_absences(session_id)


@shared_task
def tick_sessions() -> dict[str, int]:
    """Minute task advancing due sessions and re-queueing any check-in sessions stuck in closed."""
    now = timezone.now()
    missed_count = 0
    opened_count = 0
    closed_count = 0
    requeued_count = 0
    just_closed_ids = []

    missed_ids = list(
        Session.objects.filter(
            status=Session.Status.SCHEDULED,
            opened_at__isnull=True,
            close_time__lte=now,
        ).values_list('id', flat=True)
    )
    for sid in missed_ids:
        if mark_session_missed(sid, now):
            missed_count += 1

    to_open_ids = list(
        Session.objects.filter(
            status=Session.Status.SCHEDULED,
            opening_time__lte=now,
            close_time__gt=now,
        ).values_list('id', flat=True)
    )
    for sid in to_open_ids:
        if open_session(sid, now):
            opened_count += 1

    to_close_ids = list(
        Session.objects.filter(
            status=Session.Status.OPEN,
            close_time__lte=now,
        ).values_list('id', flat=True)
    )
    for sid in to_close_ids:
        if close_session(sid, now, enqueue_absences=mark_check_in_absences.delay):
            closed_count += 1
            just_closed_ids.append(sid)

    stuck_closed_ids = list(
        Session.objects.filter(
            type=Session.Type.IN,
            status=Session.Status.CLOSED,
        )
        .exclude(id__in=just_closed_ids)
        .values_list('id', flat=True)
    )
    for sid in stuck_closed_ids:
        mark_check_in_absences.delay(str(sid))
        requeued_count += 1

    return {
        'missed': missed_count,
        'opened': opened_count,
        'closed': closed_count,
        'requeued': requeued_count,
    }


@shared_task
def finalize_unreviewed_sessions() -> int:
    """Hourly task finalizing sessions unreviewed 48 hours after pending_review_at."""
    now = timezone.now()
    cutoff = now - timedelta(hours=48)
    due_ids = list(
        Session.objects.filter(
            status=Session.Status.PENDING_REVIEW,
            pending_review_at__isnull=False,
            pending_review_at__lte=cutoff,
        ).values_list('id', flat=True)
    )
    finalized_count = 0
    for sid in due_ids:
        if finalize_session(sid, now):
            finalized_count += 1
    return finalized_count
