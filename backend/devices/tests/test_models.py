"""Database constraint tests for Device and AttendanceEvent.device FK."""

from datetime import date, time, timedelta

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import TestCase
from django.utils import timezone

from accounts.models import Department, Employee
from attendance.models import AttendanceEvent, Session
from devices.models import Device, generate_device_key, hash_device_key
from shifts.models import Shift

User = get_user_model()


class DeviceModelTests(TestCase):
    """Verify uniqueness, active/revoked consistency, and PROTECT FK on Device."""

    def setUp(self):
        """Seed department, manager, employee, shift, and session."""
        self.dept = Department.objects.create(name='Operations')
        self.other_dept = Department.objects.create(name='Security')
        self.manager = User.objects.create_user(
            email='dev-mgr@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
        )
        self.employee = Employee.objects.create(name='Abebe', last_name='A', department=self.dept)
        self.shift = Shift.objects.create(
            name='Morning',
            department=self.dept,
            manager=self.manager,
            start_time=time(8, 0),
            end_time=time(16, 0),
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
        )
        now = timezone.now()
        self.session = Session.objects.create(
            shift=self.shift,
            date=date(2027, 1, 4),
            type=Session.Type.IN,
            opening_time=now,
            close_time=now + timedelta(minutes=30),
        )

    def test_ci_unique_name_per_department_and_key_hash_unique(self):
        """Reject case-variant duplicate names in same department and duplicate key hashes."""
        key_hash = hash_device_key(generate_device_key())
        Device.objects.create(department=self.dept, name='Lobby', key_hash=key_hash)

        # Same name allowed in another department.
        Device.objects.create(
            department=self.other_dept,
            name='LOBBY',
            key_hash=hash_device_key(generate_device_key()),
        )

        # Case-variant duplicate rejected in same department.
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Device.objects.create(
                    department=self.dept,
                    name='lobby',
                    key_hash=hash_device_key(generate_device_key()),
                )

        # Duplicate key_hash rejected globally.
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Device.objects.create(
                    department=self.other_dept,
                    name='Back Gate',
                    key_hash=key_hash,
                )

    def test_active_matches_revoked_at_constraint(self):
        """Enforce active=True iff revoked_at is null at the DB level."""
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Device.objects.create(
                    department=self.dept,
                    name='Bad1',
                    key_hash=hash_device_key(generate_device_key()),
                    active=True,
                    revoked_at=timezone.now(),
                )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Device.objects.create(
                    department=self.dept,
                    name='Bad2',
                    key_hash=hash_device_key(generate_device_key()),
                    active=False,
                    revoked_at=None,
                )

    def test_attendance_event_device_fk_protected(self):
        """Prevent deleting a Device referenced by an AttendanceEvent."""
        device = Device.objects.create(
            department=self.dept,
            name='Door Tablet',
            key_hash=hash_device_key(generate_device_key()),
        )
        now = timezone.now()
        AttendanceEvent.objects.create(
            session=self.session,
            employee=self.employee,
            type=Session.Type.IN,
            method=AttendanceEvent.Method.FACE,
            device=device,
            occurred_at=now,
            received_at=now,
        )
        with self.assertRaises(ProtectedError):
            Device.objects.filter(pk=device.pk).delete()
