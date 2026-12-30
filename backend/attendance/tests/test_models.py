"""Model constraint, derived property, and night-shift window tests for attendance."""

import uuid
from datetime import date, datetime, time, timedelta, timezone as dt_timezone

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import Department, Employee
from attendance.models import AttendanceEvent, Record, Session
from attendance.services import calculate_session_windows
from devices.models import Device, generate_device_key, hash_device_key
from shifts.models import Shift

User = get_user_model()


class AttendanceModelTests(TestCase):
    """Verify constraints, derived flags, append-only events, and window math."""

    def setUp(self):
        """Seed department, manager, employee, and day/night shifts."""
        self.dept = Department.objects.create(name='Operations')
        self.manager = User.objects.create_user(
            email='att-mgr@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
        )
        self.employee = Employee.objects.create(
            name='Abebe',
            last_name='Kebede',
            department=self.dept,
        )
        self.shift = Shift.objects.create(
            name='Morning',
            department=self.dept,
            manager=self.manager,
            start_time=time(8, 0),
            end_time=time(16, 0),
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
            check_in_opens_before=15,
            check_out_opens_after=0,
            session_duration=30,
        )
        self.now = timezone.now()
        self.in_session = Session.objects.create(
            shift=self.shift,
            date=date(2027, 1, 4),
            type=Session.Type.IN,
            opening_time=self.now,
            close_time=self.now + timedelta(minutes=30),
        )

    def test_session_constraints(self):
        """Enforce unique (shift, date, type), close_time > opening_time, and valid enums."""
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Session.objects.create(
                    shift=self.shift,
                    date=date(2027, 1, 4),
                    type=Session.Type.IN,
                    opening_time=self.now + timedelta(hours=1),
                    close_time=self.now + timedelta(hours=2),
                )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Session.objects.create(
                    shift=self.shift,
                    date=date(2027, 1, 5),
                    type=Session.Type.IN,
                    opening_time=self.now,
                    close_time=self.now,
                )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Session.objects.create(
                    shift=self.shift,
                    date=date(2027, 1, 5),
                    type='mid',
                    opening_time=self.now,
                    close_time=self.now + timedelta(minutes=30),
                )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Session.objects.create(
                    shift=self.shift,
                    date=date(2027, 1, 5),
                    type=Session.Type.OUT,
                    opening_time=self.now,
                    close_time=self.now + timedelta(minutes=30),
                    status='invalid',
                )

    def test_record_constraints_and_is_incomplete(self):
        """Enforce unique (employee, shift, date), checkout > checkin, and derived is_incomplete."""
        r_absent = Record.objects.create(
            shift=self.shift,
            date=date(2027, 1, 4),
            employee=self.employee,
            status=Record.Status.ABSENT,
        )
        self.assertFalse(r_absent.is_incomplete)

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Record.objects.create(
                    shift=self.shift,
                    date=date(2027, 1, 4),
                    employee=self.employee,
                    status=Record.Status.PRESENT,
                )

        # Check-in only -> incomplete.
        r_in = Record.objects.create(
            shift=self.shift,
            date=date(2027, 1, 5),
            employee=self.employee,
            status=Record.Status.PRESENT,
            check_in_at=self.now,
        )
        self.assertTrue(r_in.is_incomplete)

        # Check-out only (absent with late check-out) -> incomplete.
        r_out = Record.objects.create(
            shift=self.shift,
            date=date(2027, 1, 6),
            employee=self.employee,
            status=Record.Status.ABSENT,
            check_out_at=self.now + timedelta(hours=8),
        )
        self.assertTrue(r_out.is_incomplete)

        # Both set -> complete.
        r_both = Record.objects.create(
            shift=self.shift,
            date=date(2027, 1, 7),
            employee=self.employee,
            status=Record.Status.PRESENT,
            check_in_at=self.now,
            check_out_at=self.now + timedelta(hours=8),
        )
        self.assertFalse(r_both.is_incomplete)

        # check_out_at <= check_in_at rejected at DB level.
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Record.objects.create(
                    shift=self.shift,
                    date=date(2027, 1, 8),
                    employee=self.employee,
                    status=Record.Status.PRESENT,
                    check_in_at=self.now,
                    check_out_at=self.now,
                )

    def test_attendance_event_constraints_and_append_only(self):
        """Enforce method field rules, matching session.type, device FK, and append-only save/delete."""
        device = Device.objects.create(
            department=self.dept,
            name='Gate Tablet 1',
            key_hash=hash_device_key(generate_device_key()),
        )
        event = AttendanceEvent.objects.create(
            session=self.in_session,
            employee=self.employee,
            type=Session.Type.IN,
            method=AttendanceEvent.Method.MANUAL,
            created_by=self.manager,
            occurred_at=self.now,
            received_at=self.now,
            reason='Camera offline',
        )
        with self.assertRaises(ValidationError):
            event.reason = 'Tampered'
            event.save()
        with self.assertRaises(ValidationError):
            event.delete()

        # Face event works with a real Device FK and no created_by/reason.
        AttendanceEvent.objects.create(
            session=self.in_session,
            employee=self.employee,
            type=Session.Type.IN,
            method=AttendanceEvent.Method.FACE,
            device=device,
            occurred_at=self.now,
            received_at=self.now,
        )

        # Non-existent device UUID is rejected by the FK constraint (deferred until commit).
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                AttendanceEvent.objects.create(
                    session=self.in_session,
                    employee=self.employee,
                    type=Session.Type.IN,
                    method=AttendanceEvent.Method.FACE,
                    device_id=uuid.uuid4(),
                    occurred_at=self.now,
                    received_at=self.now,
                )
                connection.check_constraints()

        # Type mismatch rejected.
        with self.assertRaises(ValidationError):
            AttendanceEvent.objects.create(
                session=self.in_session,
                employee=self.employee,
                type=Session.Type.OUT,
                method=AttendanceEvent.Method.FACE,
                device=device,
                occurred_at=self.now,
                received_at=self.now,
            )

        # Manual event with device FK rejected by DB constraint.
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                AttendanceEvent.objects.bulk_create([
                    AttendanceEvent(
                        session=self.in_session,
                        employee=self.employee,
                        type=Session.Type.IN,
                        method=AttendanceEvent.Method.MANUAL,
                        device=device,
                        created_by=self.manager,
                        occurred_at=self.now,
                        received_at=self.now,
                        reason='Invalid',
                    )
                ])

    @override_settings(ORG_TIME_ZONE='Africa/Addis_Ababa')
    def test_calculate_session_windows_night_shift_and_midnight_open(self):
        """Compute UTC windows in ORG_TIME_ZONE for night shifts and midnight-crossing opens."""
        night = Shift.objects.create(
            name='Night',
            department=self.dept,
            manager=self.manager,
            start_time=time(22, 0),
            end_time=time(6, 0),
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
            check_in_opens_before=15,
            check_out_opens_after=0,
            session_duration=30,
        )
        # Friday 2027-01-01 (UTC+3): check-in 21:45..22:15 local -> 18:45..19:15 UTC.
        # Check-out Saturday 2027-01-02 (non-working day) 06:00..06:30 local -> 03:00..03:30 UTC.
        (in_open, in_close), (out_open, out_close) = calculate_session_windows(night, date(2027, 1, 1))
        self.assertEqual(in_open, datetime(2027, 1, 1, 18, 45, tzinfo=dt_timezone.utc))
        self.assertEqual(in_close, datetime(2027, 1, 1, 19, 15, tzinfo=dt_timezone.utc))
        self.assertEqual(out_open, datetime(2027, 1, 2, 3, 0, tzinfo=dt_timezone.utc))
        self.assertEqual(out_close, datetime(2027, 1, 2, 3, 30, tzinfo=dt_timezone.utc))

        early = Shift.objects.create(
            name='Early',
            department=self.dept,
            manager=self.manager,
            start_time=time(0, 5),
            end_time=time(8, 5),
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
            check_in_opens_before=15,
            check_out_opens_after=0,
            session_duration=30,
        )
        # Monday 2027-01-04 00:05+03:00 -> opens Sunday 2027-01-03 23:50+03:00 (20:50 UTC).
        (e_in_open, e_in_close), _ = calculate_session_windows(early, date(2027, 1, 4))
        self.assertEqual(e_in_open, datetime(2027, 1, 3, 20, 50, tzinfo=dt_timezone.utc))
        self.assertEqual(e_in_close, datetime(2027, 1, 3, 21, 20, tzinfo=dt_timezone.utc))
