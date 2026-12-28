"""Database models for append-only audit history."""

import uuid

from django.conf import settings
from django.db import models


class Audit(models.Model):
    """Immutable record of a state-changing action performed by a user or job."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='audit_entries',
    )
    action = models.CharField(max_length=100)
    date = models.DateField()
    time = models.TimeField()
    entity_type = models.CharField(max_length=100)
    entity_id = models.UUIDField()
    old_value = models.JSONField(null=True, blank=True)
    new_value = models.JSONField(null=True, blank=True)
    reason = models.TextField(null=True, blank=True)

    class Meta:
        ordering = ['-date', '-time', 'id']

    def __str__(self) -> str:
        """Return a readable summary of the audit entry."""
        return f'{self.action} {self.entity_type}:{self.entity_id}'
