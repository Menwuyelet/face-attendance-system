"""Database model and key-hashing helper for registered capture devices."""

import hashlib
import secrets
import uuid

from django.db import models
from django.db.models import F, Q
from django.db.models.functions import Lower


def generate_device_key() -> str:
    """Generate a random URL-safe plaintext key for a capture device."""
    return secrets.token_urlsafe(32)


def hash_device_key(raw_key: str) -> str:
    """Return the SHA-256 hex digest of a device key for indexed lookup."""
    return hashlib.sha256(raw_key.encode('utf-8')).hexdigest()


class Device(models.Model):
    """Registered department capture device authenticated with a revocable key."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    department = models.ForeignKey(
        'accounts.Department',
        on_delete=models.PROTECT,
        related_name='devices',
    )
    name = models.CharField(max_length=150)
    key_hash = models.CharField(max_length=64, unique=True)
    active = models.BooleanField(default=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['department__name', 'name']
        constraints = [
            models.UniqueConstraint(
                F('department'),
                Lower('name'),
                name='device_department_name_ci_unique',
            ),
            models.CheckConstraint(
                condition=(
                    Q(active=True, revoked_at__isnull=True)
                    | Q(active=False, revoked_at__isnull=False)
                ),
                name='device_active_matches_revoked_at',
            ),
        ]

    def save(self, *args, **kwargs):
        """Strip leading and trailing whitespace from device names before saving."""
        if self.name is not None:
            self.name = self.name.strip()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        """Return a readable device label."""
        return f'{self.name} ({self.department.name})'
