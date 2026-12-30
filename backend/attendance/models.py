"""Database models for attendance sessions, daily records, and append-only events."""

import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q


class Session(models.Model):
    """One check-in or check-out window for a shift on its start date."""

    class Type(models.TextChoices):
        IN = 'in', 'Check-in'
        OUT = 'out', 'Check-out'

    class Status(models.TextChoices):
        SCHEDULED = 'scheduled', 'Scheduled'
        OPEN = 'open', 'Open'
        CLOSED = 'closed', 'Closed'
        PENDING_REVIEW = 'pending_review', 'Pending review'
        APPROVED = 'approved', 'Approved'
        FINALIZED_UNREVIEWED = 'finalized_unreviewed', 'Finalized unreviewed'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    shift = models.ForeignKey(
        'shifts.Shift',
        on_delete=models.PROTECT,
        related_name='sessions',
    )
    date = models.DateField()
    type = models.CharField(max_length=3, choices=Type.choices)
    opening_time = models.DateTimeField()
    close_time = models.DateTimeField()
    opened_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    pending_review_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='approved_sessions',
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(
        max_length=25,
        choices=Status.choices,
        default=Status.SCHEDULED,
    )

    class Meta:
        ordering = ['-date', 'shift__name', 'type']
        constraints = [
            models.UniqueConstraint(
                fields=['shift', 'date', 'type'],
                name='session_shift_date_type_unique',
            ),
            models.CheckConstraint(
                condition=Q(close_time__gt=F('opening_time')),
                name='session_close_after_opening',
            ),
            models.CheckConstraint(
                condition=Q(type__in=['in', 'out']),
                name='session_type_valid',
            ),
            models.CheckConstraint(
                condition=Q(
                    status__in=[
                        'scheduled',
                        'open',
                        'closed',
                        'pending_review',
                        'approved',
                        'finalized_unreviewed',
                    ]
                ),
                name='session_status_valid',
            ),
        ]

    @property
    def is_missed(self) -> bool:
        """Return True if the session entered review without ever opening."""
        return self.opened_at is None and self.status in (
            self.Status.PENDING_REVIEW,
            self.Status.APPROVED,
            self.Status.FINALIZED_UNREVIEWED,
        )

    def __str__(self) -> str:
        """Return a readable session label."""
        return f'{self.shift_id} {self.date} ({self.type}) [{self.status}]'


class Record(models.Model):
    """One employee's attendance result for a shift on its start date."""

    class Status(models.TextChoices):
        ABSENT = 'absent', 'Absent'
        PRESENT = 'present', 'Present'
        LATE = 'late', 'Late'
        ON_LEAVE = 'on_leave', 'On leave'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    shift = models.ForeignKey(
        'shifts.Shift',
        on_delete=models.PROTECT,
        related_name='records',
    )
    date = models.DateField()
    employee = models.ForeignKey(
        'accounts.Employee',
        on_delete=models.PROTECT,
        related_name='attendance_records',
    )
    status = models.CharField(max_length=10, choices=Status.choices)
    check_in_at = models.DateTimeField(null=True, blank=True)
    check_out_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-date', 'employee__name', 'employee__last_name']
        constraints = [
            models.UniqueConstraint(
                fields=['employee', 'shift', 'date'],
                name='record_employee_shift_date_unique',
            ),
            models.CheckConstraint(
                condition=Q(status__in=['absent', 'present', 'late', 'on_leave']),
                name='record_status_valid',
            ),
            models.CheckConstraint(
                condition=(
                    Q(check_in_at__isnull=True)
                    | Q(check_out_at__isnull=True)
                    | Q(check_out_at__gt=F('check_in_at'))
                ),
                name='record_checkout_after_checkin',
            ),
        ]

    @property
    def is_incomplete(self) -> bool:
        """Return True only when exactly one of check_in_at and check_out_at is set."""
        return bool(self.check_in_at) != bool(self.check_out_at)

    def __str__(self) -> str:
        """Return a concise description of the attendance record."""
        return f'{self.employee_id} {self.shift_id} {self.date} [{self.status}]'


class AttendanceEvent(models.Model):
    """Append-only evidence row for one face scan or manual attendance entry."""

    class Method(models.TextChoices):
        FACE = 'face', 'Face'
        MANUAL = 'manual', 'Manual'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(
        Session,
        on_delete=models.PROTECT,
        related_name='events',
    )
    employee = models.ForeignKey(
        'accounts.Employee',
        on_delete=models.PROTECT,
        related_name='attendance_events',
    )
    type = models.CharField(max_length=3, choices=Session.Type.choices)
    method = models.CharField(max_length=10, choices=Method.choices)
    # TODO: Convert device_id to ForeignKey('devices.Device', on_delete=models.PROTECT)
    # once the devices app and Device model exist.
    device_id = models.UUIDField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='created_attendance_events',
    )
    occurred_at = models.DateTimeField()
    received_at = models.DateTimeField()
    reason = models.TextField(null=True, blank=True)

    class Meta:
        ordering = ['occurred_at', 'received_at', 'id']
        constraints = [
            models.CheckConstraint(
                condition=Q(type__in=['in', 'out']),
                name='attendance_event_type_valid',
            ),
            models.CheckConstraint(
                condition=Q(method__in=['face', 'manual']),
                name='attendance_event_method_valid',
            ),
            models.CheckConstraint(
                condition=(
                    (
                        Q(method='manual')
                        & Q(created_by__isnull=False)
                        & Q(reason__isnull=False)
                        & ~Q(reason='')
                        & Q(device_id__isnull=True)
                    )
                    | (
                        Q(method='face')
                        & Q(device_id__isnull=False)
                        & Q(created_by__isnull=True)
                        & Q(reason__isnull=True)
                    )
                ),
                name='attendance_event_method_fields_valid',
            ),
        ]

    def clean(self):
        """Enforce session type matching and non-blank reason for manual events."""
        super().clean()
        if self.session_id and self.type != self.session.type:
            raise ValidationError({'type': 'Event type must match session.type.'})
        if self.method == self.Method.MANUAL:
            if not self.reason or not self.reason.strip():
                raise ValidationError({'reason': 'Manual events require a non-blank reason.'})

    def save(self, *args, **kwargs):
        """Block updates on existing events and validate invariants on insert."""
        if not self._state.adding:
            raise ValidationError('AttendanceEvent records are append-only and cannot be modified.')
        if isinstance(self.reason, str):
            self.reason = self.reason.strip()
        if self.session_id and self.type != self.session.type:
            raise ValidationError({'type': 'Event type must match session.type.'})
        if self.method == self.Method.MANUAL and (not self.reason or not self.reason.strip()):
            raise ValidationError({'reason': 'Manual events require a non-blank reason.'})
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        """Prevent deleting append-only attendance events."""
        raise ValidationError('AttendanceEvent records are append-only and cannot be deleted.')

    def __str__(self) -> str:
        """Return a readable summary of the event."""
        return f'{self.employee_id} {self.type} ({self.method}) @ {self.occurred_at.isoformat()}'
