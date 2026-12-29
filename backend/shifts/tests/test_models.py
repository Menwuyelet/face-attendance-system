"""Database constraint and concurrency tests for Shift and ShiftAssignment."""

import threading
from datetime import date, time, timedelta

from django.contrib.auth import get_user_model
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Department, Employee
from shifts.models import Shift, ShiftAssignment
from shifts.services import active_or_future_assignments, is_exclusion_violation, org_today

User = get_user_model()


class ShiftConstraintTests(TestCase):
    """Verify DB-level constraints and properties on Shift and ShiftAssignment."""

    def setUp(self):
        """Create department, manager, employee, and base shift."""
        self.dept = Department.objects.create(name='Operations')
        self.manager = User.objects.create_user(
            email='mgr@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SHIFT_MANAGER,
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

    def test_night_shift_property(self):
        """Identify shifts where end_time is earlier than start_time as night shifts."""
        night = Shift.objects.create(
            name='Night',
            department=self.dept,
            manager=self.manager,
            start_time=time(22, 0),
            end_time=time(6, 0),
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
        )
        self.assertFalse(self.shift.is_night_shift)
        self.assertTrue(night.is_night_shift)

    def test_shift_name_ci_unique_per_department(self):
        """Reject case-variant duplicate shift names in the same department, allow in another."""
        other_dept = Department.objects.create(name='Security')
        Shift.objects.create(
            name='MORNING',
            department=other_dept,
            manager=self.manager,
            start_time=time(8, 0),
            end_time=time(16, 0),
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Shift.objects.bulk_create([
                    Shift(
                        name='morning',
                        department=self.dept,
                        manager=self.manager,
                        start_time=time(9, 0),
                        end_time=time(17, 0),
                        working_days=[1, 2, 3, 4, 5],
                        grace_period=10,
                    )
                ])

    def test_shift_grace_period_check_constraint(self):
        """Enforce grace_period < session_duration - check_in_opens_before at DB level."""
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Shift.objects.create(
                    name='BadGrace',
                    department=self.dept,
                    manager=self.manager,
                    start_time=time(8, 0),
                    end_time=time(16, 0),
                    working_days=[1, 2, 3, 4, 5],
                    grace_period=15,
                    check_in_opens_before=15,
                    session_duration=30,
                )

    def test_assignment_end_date_before_start_date_rejected(self):
        """Reject assignments where end_date is earlier than start_date."""
        today = date(2026, 12, 30)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ShiftAssignment.objects.create(
                    employee=self.employee,
                    shift=self.shift,
                    start_date=today,
                    end_date=today - timedelta(days=1),
                )

    def test_assignment_inclusive_overlap_rejected(self):
        """Reject sequential assignments sharing even a single boundary day."""
        d1 = date(2026, 12, 30)
        ShiftAssignment.objects.create(
            employee=self.employee,
            shift=self.shift,
            start_date=d1,
            end_date=d1 + timedelta(days=5),
        )
        with self.assertRaises(IntegrityError) as ctx:
            with transaction.atomic():
                ShiftAssignment.objects.create(
                    employee=self.employee,
                    shift=self.shift,
                    start_date=d1 + timedelta(days=5),
                    end_date=d1 + timedelta(days=10),
                )
        self.assertTrue(is_exclusion_violation(ctx.exception))


class ShiftAssignmentConcurrencyTests(TransactionTestCase):
    """Verify PostgreSQL ExclusionConstraint blocks concurrent overlapping inserts."""

    def test_concurrent_overlapping_inserts_allow_only_one(self):
        """Launch two threads simultaneously inserting overlapping ranges for one employee."""
        dept = Department.objects.create(name='Ops')
        manager = User.objects.create_user(
            email='conc-mgr@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SHIFT_MANAGER,
        )
        employee = Employee.objects.create(
            name='Sara',
            last_name='Bekele',
            department=dept,
        )
        shift = Shift.objects.create(
            name='Day',
            department=dept,
            manager=manager,
            start_time=time(8, 0),
            end_time=time(16, 0),
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
        )

        barrier = threading.Barrier(2)
        results: list[str] = []
        results_lock = threading.Lock()
        start = date(2027, 1, 1)

        def insert_overlapping(offset_days: int):
            """Wait at the barrier then attempt an overlapping ShiftAssignment insert."""
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                ShiftAssignment.objects.create(
                    employee=employee,
                    shift=shift,
                    start_date=start + timedelta(days=offset_days),
                    end_date=start + timedelta(days=offset_days + 5),
                )
                outcome = 'created'
            except IntegrityError as exc:
                outcome = 'exclusion_violation' if is_exclusion_violation(exc) else f'other:{exc}'
            finally:
                connection.close()
            with results_lock:
                results.append(outcome)

        t1 = threading.Thread(target=insert_overlapping, args=(0,))
        t2 = threading.Thread(target=insert_overlapping, args=(2,))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertEqual(sorted(results), ['created', 'exclusion_violation'])
        self.assertEqual(ShiftAssignment.objects.filter(employee=employee).count(), 1)

    def test_concurrent_deactivate_versus_assign_leaves_no_active_or_future_assignment(self):
        """Race deactivate and shift-assign; deactivated employee must end with zero active/future assignments."""
        dept = Department.objects.create(name='Ops')
        hr_user = User.objects.create_user(
            email='conc-hr@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.HR,
            must_change_password=False,
        )
        manager = User.objects.create_user(
            email='conc-mgr2@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
        )
        employee = Employee.objects.create(
            name='Hana',
            last_name='Tadesse',
            department=dept,
        )
        shift = Shift.objects.create(
            name='Morning',
            department=dept,
            manager=manager,
            start_time=time(8, 0),
            end_time=time(16, 0),
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
        )

        deactivate_url = reverse('employees-deactivate', kwargs={'pk': employee.pk})
        assign_url = reverse('employee-shift-assignments', kwargs={'employee_pk': employee.pk})
        tomorrow = org_today() + timedelta(days=1)

        barrier = threading.Barrier(2)
        outcomes: dict[str, int] = {}
        outcomes_lock = threading.Lock()

        def run_deactivate():
            """Call employee deactivate endpoint concurrently after hitting the barrier."""
            close_old_connections()
            client = APIClient()
            client.force_authenticate(user=hr_user)
            try:
                barrier.wait(timeout=5)
                res = client.post(deactivate_url)
                with outcomes_lock:
                    outcomes['deactivate'] = res.status_code
            finally:
                connection.close()

        def run_assign():
            """Call shift assignment endpoint concurrently after hitting the barrier."""
            close_old_connections()
            client = APIClient()
            client.force_authenticate(user=hr_user)
            try:
                barrier.wait(timeout=5)
                res = client.post(
                    assign_url,
                    {'shift_id': str(shift.id), 'start_date': tomorrow.isoformat()},
                    format='json',
                )
                with outcomes_lock:
                    outcomes['assign'] = res.status_code
            finally:
                connection.close()

        t1 = threading.Thread(target=run_deactivate)
        t2 = threading.Thread(target=run_assign)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertEqual(outcomes['deactivate'], status.HTTP_200_OK)
        self.assertIn(outcomes['assign'], (status.HTTP_201_CREATED, status.HTTP_409_CONFLICT))

        employee.refresh_from_db()
        self.assertIsNotNone(employee.deactivated_at)
        self.assertEqual(active_or_future_assignments().filter(employee=employee).count(), 0)
