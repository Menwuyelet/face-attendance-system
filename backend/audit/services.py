"""Service helpers for creating audit log entries in UTC."""

from django.utils import timezone

from .models import Audit


def log_audit(
    *,
    actor,
    action: str,
    entity_type: str,
    entity_id,
    old_value: dict | None = None,
    new_value: dict | None = None,
    reason: str | None = None,
) -> Audit:
    """Create and persist an Audit entry using the current UTC date and time.

    Callers should invoke this inside transaction.atomic() alongside the
    state change it records. Never pass passwords, hashes, or tokens.
    """
    now = timezone.now()
    return Audit.objects.create(
        actor=actor,
        action=action,
        date=now.date(),
        time=now.time(),
        entity_type=entity_type,
        entity_id=entity_id,
        old_value=old_value,
        new_value=new_value,
        reason=reason,
    )
