"""Database model for encrypted employee face embeddings."""

import uuid

from django.db import models


class Biometrics(models.Model):
    """Encrypted face embedding linked one-to-one with an employee."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    employee = models.OneToOneField(
        'accounts.Employee',
        on_delete=models.PROTECT,
        related_name='biometrics',
    )
    encrypted_data = models.BinaryField()

    class Meta:
        verbose_name_plural = 'biometrics'

    def __str__(self) -> str:
        """Return a safe label without exposing encrypted embedding bytes."""
        return f'Biometrics({self.employee_id})'
