"""Database constraint and concurrency tests for the Leave model."""

import threading
from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Department, Employee
from leaves.models import Leave
from shifts.services import is_exclusion_violation, org_today

User = get_user_model()


class LeaveConstraintTests(TestCase):
    """Verify DB-level CheckConstraint and ExclusionConstraint on Leave."""

    def setUp(self):
        """Create department and employee."""
        self.dept = Department.objects.create(name='Operations')
        self.employee = Employee.objects.create(
            name='Abebe',
            last_name='Kebede',
            department=self.dept,
        )

    def test_end_date_before_start_date_rejected(self):
        """Reject leave records where end_date is earlier than start_date."""
        d1 = date(2026, 12, 30)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Leave.objects.create(
                    employee=self.employee,
                    start_date=d1,
                    end_date=d1 - timedelta(days=1),
                    reason='Invalid range',
                )

    def test_inclusive_overlap_rejected(self):
        """Reject sequential leave ranges sharing even a single boundary day."""
        d1 = date(2026, 12, 30)
        Leave.objects.create(
            employee=self.employee,
            start_date=d1,
            end_date=d1 + timedelta(days=3),
            reason='Annual leave',
        )
        with self.assertRaises(IntegrityError) as ctx:
            with transaction.atomic():
                Leave.objects.create(
                    employee=self.employee,
                    start_date=d1 + timedelta(days=3),
                    end_date=d1 + timedelta(days=6),
                    reason='Overlapping leave',
                )
        self.assertTrue(is_exclusion_violation(ctx.exception))


class LeaveConcurrencyTests(TransactionTestCase):
    """Verify employee row locking and ExclusionConstraint serialize overlapping leave creates."""

    def test_concurrent_overlapping_leave_posts_allow_only_one(self):
        """Race two POST /leaves/ requests with overlapping ranges for the same employee."""
        dept = Department.objects.create(name='Ops')
        hr_user = User.objects.create_user(
            email='leave-conc-hr@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.HR,
            must_change_password=False,
        )
        employee = Employee.objects.create(
            name='Sara',
            last_name='Bekele',
            department=dept,
        )
        url = reverse('leaves-list-create')
        today = org_today()
        barrier = threading.Barrier(2)
        outcomes: list[int] = []
        outcomes_lock = threading.Lock()

        def create_leave(offset_start: int, offset_end: int):
            """Wait at the barrier then POST an overlapping leave range."""
            close_old_connections()
            client = APIClient()
            client.force_authenticate(user=hr_user)
            try:
                barrier.wait(timeout=5)
                res = client.post(
                    url,
                    {
                        'employee_id': str(employee.id),
                        'start_date': (today + timedelta(days=offset_start)).isoformat(),
                        'end_date': (today + timedelta(days=offset_end)).isoformat(),
                        'reason': 'Annual leave',
                    },
                    format='json',
                )
                with outcomes_lock:
                    outcomes.append(res.status_code)
            finally:
                connection.close()

        t1 = threading.Thread(target=create_leave, args=(1, 5))
        t2 = threading.Thread(target=create_leave, args=(3, 7))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertEqual(sorted(outcomes), [status.HTTP_201_CREATED, status.HTTP_409_CONFLICT])
        self.assertEqual(Leave.objects.filter(employee=employee).count(), 1)
