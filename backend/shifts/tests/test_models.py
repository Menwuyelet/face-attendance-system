"""Database constraint and concurrency tests for shifts, assignments, and substitutions."""

import threading
from datetime import date, time, timedelta

from django.contrib.auth import get_user_model
from django.db import IntegrityError, OperationalError, close_old_connections, connection, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Department, Employee
from shifts.models import ManagerSubstitution, Shift, ShiftAssignment
from shifts.services import (
    active_or_future_assignments,
    active_or_future_substitutions,
    is_exclusion_violation,
    org_today,
)

User = get_user_model()


def _is_deadlock_detected(exc: Exception) -> bool:
    """Return True when a DB OperationalError is a PostgreSQL deadlock (40P01)."""
    cause = getattr(exc, '__cause__', None)
    return getattr(cause, 'sqlstate', None) == '40P01'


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


class ManagerSubstitutionConstraintTests(TestCase):
    """Verify DB-level constraints on ManagerSubstitution."""

    def setUp(self):
        """Create department, managers, creator, and base shift."""
        self.dept = Department.objects.create(name='Operations')
        self.manager = User.objects.create_user(
            email='sub-mgr@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SHIFT_MANAGER,
        )
        self.substitute = User.objects.create_user(
            email='sub-cover@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SHIFT_MANAGER,
        )
        self.hr = User.objects.create_user(
            email='sub-hr@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.HR,
        )
        self.shift = Shift.objects.create(
            name='Morning',
            department=self.dept,
            manager=self.manager,
            start_time=time(8, 0),
            end_time=time(16, 0),
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
        )

    def test_substitution_end_date_before_start_date_rejected(self):
        """Reject substitutions where end_date is earlier than start_date."""
        today = date(2026, 12, 30)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ManagerSubstitution.objects.create(
                    shift=self.shift,
                    substitute=self.substitute,
                    start_date=today,
                    end_date=today - timedelta(days=1),
                    created_by=self.hr,
                )

    def test_substitution_inclusive_overlap_rejected(self):
        """Reject sequential substitutions sharing even a single boundary day."""
        d1 = date(2026, 12, 30)
        ManagerSubstitution.objects.create(
            shift=self.shift,
            substitute=self.substitute,
            start_date=d1,
            end_date=d1 + timedelta(days=3),
            created_by=self.hr,
        )
        with self.assertRaises(IntegrityError) as ctx:
            with transaction.atomic():
                ManagerSubstitution.objects.create(
                    shift=self.shift,
                    substitute=self.substitute,
                    start_date=d1 + timedelta(days=3),
                    end_date=d1 + timedelta(days=6),
                    created_by=self.hr,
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
            except OperationalError as exc:
                outcome = 'deadlock_detected' if _is_deadlock_detected(exc) else f'other:{exc}'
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

        self.assertIn(
            sorted(results),
            (['created', 'exclusion_violation'], ['created', 'deadlock_detected']),
        )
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


class SubstitutionConcurrencyTests(TransactionTestCase):
    """Verify exclusion constraints and lock ordering under concurrent substitution/archive races."""

    def _seed_actors(self):
        """Create department, admin, HR, regular manager, candidate user, and shift."""
        dept = Department.objects.create(name='Ops')
        admin_user = User.objects.create_user(
            email='race-admin@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SYSTEM_ADMIN,
            must_change_password=False,
        )
        hr_user = User.objects.create_user(
            email='race-hr@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.HR,
            must_change_password=False,
        )
        manager = User.objects.create_user(
            email='race-mgr@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
        )
        candidate = User.objects.create_user(
            email='race-cand@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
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
        return dept, admin_user, hr_user, manager, candidate, shift

    def _race_two_requests(self, fn_a, fn_b) -> dict[str, int]:
        """Run two callables simultaneously behind a barrier and return their HTTP status codes."""
        barrier = threading.Barrier(2)
        outcomes: dict[str, int] = {}
        outcomes_lock = threading.Lock()

        def worker(key: str, fn):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                code = fn()
                with outcomes_lock:
                    outcomes[key] = code
            finally:
                connection.close()

        t1 = threading.Thread(target=worker, args=('a', fn_a))
        t2 = threading.Thread(target=worker, args=('b', fn_b))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        return outcomes

    def test_concurrent_overlapping_substitutions_allow_only_one(self):
        """Launch two threads inserting overlapping substitutions on the same shift."""
        _, _, hr_user, _, candidate, shift = self._seed_actors()
        barrier = threading.Barrier(2)
        results: list[str] = []
        results_lock = threading.Lock()
        start = date(2027, 1, 1)

        def insert_overlapping(offset_days: int):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                ManagerSubstitution.objects.create(
                    shift=shift,
                    substitute=candidate,
                    start_date=start + timedelta(days=offset_days),
                    end_date=start + timedelta(days=offset_days + 4),
                    created_by=hr_user,
                )
                outcome = 'created'
            except IntegrityError as exc:
                outcome = 'exclusion_violation' if is_exclusion_violation(exc) else f'other:{exc}'
            except OperationalError as exc:
                outcome = 'deadlock_detected' if _is_deadlock_detected(exc) else f'other:{exc}'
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

        self.assertIn(
            sorted(results),
            (['created', 'exclusion_violation'], ['created', 'deadlock_detected']),
        )
        self.assertEqual(ManagerSubstitution.objects.filter(shift=shift).count(), 1)

    def test_concurrent_archive_versus_create_shift_manager(self):
        """Race user archive against creating a shift managed by that user."""
        dept, admin_user, hr_user, _, candidate, _ = self._seed_actors()
        archive_url = reverse('users-archive', kwargs={'pk': candidate.pk})
        create_url = reverse('shifts-list-create')

        def call_archive():
            client = APIClient()
            client.force_authenticate(user=admin_user)
            return client.post(archive_url).status_code

        def call_create_shift():
            client = APIClient()
            client.force_authenticate(user=hr_user)
            return client.post(
                create_url,
                {
                    'name': 'Evening',
                    'department_id': str(dept.id),
                    'manager_id': str(candidate.id),
                    'start_time': '16:00:00',
                    'end_time': '22:00:00',
                    'working_days': [1, 2, 3, 4, 5],
                    'grace_period': 10,
                },
                format='json',
            ).status_code

        outcomes = self._race_two_requests(call_archive, call_create_shift)
        self.assertIn(
            (outcomes['a'], outcomes['b']),
            ((status.HTTP_200_OK, status.HTTP_400_BAD_REQUEST), (status.HTTP_409_CONFLICT, status.HTTP_201_CREATED)),
        )
        candidate.refresh_from_db()
        if candidate.archived_at is not None:
            self.assertEqual(Shift.objects.filter(manager=candidate).count(), 0)
        else:
            self.assertEqual(Shift.objects.filter(manager=candidate).count(), 1)

    def test_concurrent_archive_versus_reassign_shift_manager(self):
        """Race user archive against reassigning an existing shift's manager to that user."""
        _, admin_user, hr_user, _, candidate, shift = self._seed_actors()
        archive_url = reverse('users-archive', kwargs={'pk': candidate.pk})
        patch_url = reverse('shifts-detail', kwargs={'pk': shift.pk})

        def call_archive():
            client = APIClient()
            client.force_authenticate(user=admin_user)
            return client.post(archive_url).status_code

        def call_patch_shift():
            client = APIClient()
            client.force_authenticate(user=hr_user)
            return client.patch(patch_url, {'manager_id': str(candidate.id)}, format='json').status_code

        outcomes = self._race_two_requests(call_archive, call_patch_shift)
        self.assertIn(
            (outcomes['a'], outcomes['b']),
            ((status.HTTP_200_OK, status.HTTP_400_BAD_REQUEST), (status.HTTP_409_CONFLICT, status.HTTP_200_OK)),
        )
        candidate.refresh_from_db()
        if candidate.archived_at is not None:
            self.assertEqual(Shift.objects.filter(manager=candidate).count(), 0)
        else:
            self.assertEqual(Shift.objects.filter(manager=candidate).count(), 1)

    def test_concurrent_archive_versus_create_substitution(self):
        """Race user archive against creating a substitution for that user."""
        _, admin_user, hr_user, _, candidate, shift = self._seed_actors()
        today = org_today()
        archive_url = reverse('users-archive', kwargs={'pk': candidate.pk})
        sub_url = reverse('shift-substitutions-list-create', kwargs={'shift_pk': shift.pk})

        def call_archive():
            client = APIClient()
            client.force_authenticate(user=admin_user)
            return client.post(archive_url).status_code

        def call_create_sub():
            client = APIClient()
            client.force_authenticate(user=hr_user)
            return client.post(
                sub_url,
                {
                    'substitute_id': str(candidate.id),
                    'start_date': (today + timedelta(days=1)).isoformat(),
                    'end_date': (today + timedelta(days=3)).isoformat(),
                },
                format='json',
            ).status_code

        outcomes = self._race_two_requests(call_archive, call_create_sub)
        self.assertIn(
            (outcomes['a'], outcomes['b']),
            ((status.HTTP_200_OK, status.HTTP_400_BAD_REQUEST), (status.HTTP_409_CONFLICT, status.HTTP_201_CREATED)),
        )
        candidate.refresh_from_db()
        if candidate.archived_at is not None:
            self.assertEqual(active_or_future_substitutions(candidate, today).count(), 0)
        else:
            self.assertEqual(active_or_future_substitutions(candidate, today).count(), 1)

    def test_concurrent_archive_versus_update_substitution(self):
        """Race user archive against updating an upcoming substitution to that user."""
        _, admin_user, hr_user, _, candidate, shift = self._seed_actors()
        other_sub = User.objects.create_user(
            email='race-other@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
        )
        today = org_today()
        substitution = ManagerSubstitution.objects.create(
            shift=shift,
            substitute=other_sub,
            start_date=today + timedelta(days=2),
            end_date=today + timedelta(days=5),
            created_by=hr_user,
        )
        archive_url = reverse('users-archive', kwargs={'pk': candidate.pk})
        patch_url = reverse('substitutions-detail', kwargs={'pk': substitution.pk})

        def call_archive():
            client = APIClient()
            client.force_authenticate(user=admin_user)
            return client.post(archive_url).status_code

        def call_patch_sub():
            client = APIClient()
            client.force_authenticate(user=hr_user)
            return client.patch(patch_url, {'substitute_id': str(candidate.id)}, format='json').status_code

        outcomes = self._race_two_requests(call_archive, call_patch_sub)
        self.assertIn(
            (outcomes['a'], outcomes['b']),
            ((status.HTTP_200_OK, status.HTTP_400_BAD_REQUEST), (status.HTTP_409_CONFLICT, status.HTTP_200_OK)),
        )
        candidate.refresh_from_db()
        if candidate.archived_at is not None:
            self.assertEqual(active_or_future_substitutions(candidate, today).count(), 0)
        else:
            self.assertEqual(active_or_future_substitutions(candidate, today).count(), 1)
