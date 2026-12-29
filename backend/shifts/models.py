"""Database models for shifts, employee shift assignments, and manager substitutions."""

import uuid

from django.conf import settings
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import DateRangeField, RangeOperators
from django.db import models
from django.db.models import F, Func, Q, Value
from django.db.models.functions import Lower


class Shift(models.Model):
    """Recurring work schedule owned by a department and managed by a shift manager."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=150)
    department = models.ForeignKey(
        'accounts.Department',
        on_delete=models.PROTECT,
        related_name='shifts',
    )
    manager = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='managed_shifts',
    )
    start_time = models.TimeField()
    end_time = models.TimeField()
    working_days = models.JSONField()
    grace_period = models.IntegerField()
    check_in_opens_before = models.IntegerField(default=15)
    check_out_opens_after = models.IntegerField(default=0)
    session_duration = models.IntegerField(default=30)

    class Meta:
        ordering = ['department__name', 'name']
        constraints = [
            models.UniqueConstraint(
                F('department'),
                Lower('name'),
                name='shift_department_name_ci_unique',
            ),
            models.CheckConstraint(
                condition=Q(check_in_opens_before__gte=0),
                name='shift_check_in_opens_before_nonneg',
            ),
            models.CheckConstraint(
                condition=Q(check_out_opens_after__gte=0),
                name='shift_check_out_opens_after_nonneg',
            ),
            models.CheckConstraint(
                condition=Q(session_duration__gt=0),
                name='shift_session_duration_pos',
            ),
            models.CheckConstraint(
                condition=Q(grace_period__gte=0),
                name='shift_grace_period_nonneg',
            ),
            models.CheckConstraint(
                condition=Q(grace_period__lt=F('session_duration') - F('check_in_opens_before')),
                name='shift_grace_period_within_open_window',
            ),
        ]

    def save(self, *args, **kwargs):
        """Strip whitespace from shift names before saving."""
        if self.name is not None:
            self.name = self.name.strip()
        super().save(*args, **kwargs)

    @property
    def is_night_shift(self) -> bool:
        """Return True when end_time is earlier than start_time (crosses midnight)."""
        return self.end_time < self.start_time

    def __str__(self) -> str:
        """Return a readable shift label."""
        return f'{self.name} ({self.department.name})'


class ShiftAssignment(models.Model):
    """Inclusive date range assigning an employee to a shift."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    employee = models.ForeignKey(
        'accounts.Employee',
        on_delete=models.PROTECT,
        related_name='shift_assignments',
    )
    shift = models.ForeignKey(
        Shift,
        on_delete=models.PROTECT,
        related_name='assignments',
    )
    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ['-start_date', 'id']
        constraints = [
            models.CheckConstraint(
                condition=Q(end_date__isnull=True) | Q(end_date__gte=F('start_date')),
                name='shift_assignment_end_after_start',
            ),
            ExclusionConstraint(
                name='shift_assignment_no_overlap',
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

    def __str__(self) -> str:
        """Return a concise description of the assignment range."""
        end = self.end_date.isoformat() if self.end_date else 'ongoing'
        return f'{self.employee_id} -> {self.shift_id} ({self.start_date}..{end})'


class ManagerSubstitution(models.Model):
    """Inclusive date range assigning a substitute shift manager to a shift."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    shift = models.ForeignKey(
        Shift,
        on_delete=models.PROTECT,
        related_name='substitutions',
    )
    substitute = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='manager_substitutions',
    )
    start_date = models.DateField()
    end_date = models.DateField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='created_substitutions',
    )

    class Meta:
        ordering = ['-start_date', 'id']
        constraints = [
            models.CheckConstraint(
                condition=Q(end_date__gte=F('start_date')),
                name='manager_substitution_end_after_start',
            ),
            ExclusionConstraint(
                name='manager_substitution_no_overlap',
                expressions=[
                    ('shift', RangeOperators.EQUAL),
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

    def __str__(self) -> str:
        """Return a concise description of the substitution range."""
        return f'{self.shift_id}: {self.substitute_id} ({self.start_date}..{self.end_date})'
