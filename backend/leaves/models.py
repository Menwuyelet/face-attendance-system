"""Database model for employee leave date ranges."""

import uuid

from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import DateRangeField, RangeOperators
from django.db import models
from django.db.models import F, Func, Q, Value


class Leave(models.Model):
    """Inclusive date range during which an employee is excused from attendance."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    employee = models.ForeignKey(
        'accounts.Employee',
        on_delete=models.PROTECT,
        related_name='leaves',
    )
    start_date = models.DateField()
    end_date = models.DateField()
    reason = models.TextField()

    class Meta:
        ordering = ['-start_date', 'id']
        constraints = [
            models.CheckConstraint(
                condition=Q(end_date__gte=F('start_date')),
                name='leave_end_after_start',
            ),
            ExclusionConstraint(
                name='leave_no_overlap',
                expressions=[
                    ('employee', RangeOperators.EQUAL),
                    (
                        Func(
                            'start_date',
                            'end_date',
                            Value('[]'),
                            function='daterange',
                            output_field=DateRangeField(),
                        ),
                        RangeOperators.OVERLAPS,
                    ),
                ],
            ),
        ]

    def save(self, *args, **kwargs):
        """Strip surrounding whitespace from reason before saving."""
        if self.reason is not None:
            self.reason = self.reason.strip()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        """Return a concise description of the leave range."""
        return f'{self.employee_id} ({self.start_date}..{self.end_date})'
