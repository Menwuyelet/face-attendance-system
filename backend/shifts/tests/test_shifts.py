"""API tests for shifts, session settings, assignments, scoping, and deactivation."""

import threading
import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import close_old_connections, connection
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from accounts.models import Department, Employee
from audit.models import Audit
from shifts.models import Shift, ShiftAssignment
from shifts.services import org_today, validate_shift_timing

User = get_user_model()

TEST_CACHE_SETTINGS = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'shifts-test-cache',
    }
}


@override_settings(CACHES=TEST_CACHE_SETTINGS)
class ShiftAndAssignmentAPITests(APITestCase):
    """Verify shift, session-settings, and shift-assignment API endpoints and rules."""

    def setUp(self):
        """Seed roles, departments, employees, and shifts for API tests."""
        cache.clear()
        self.password = 'Str0ng!Passphrase#2026'
        self.today = org_today()
        self.ops = Department.objects.create(name='Operations')
        self.security = Department.objects.create(name='Security')

        self.admin_user = User.objects.create_user(
            email='admin@example.com',
            password=self.password,
            role=User.Role.SYSTEM_ADMIN,
            must_change_password=False,
        )
        self.hr_user = User.objects.create_user(
            email='hr@example.com',
            password=self.password,
            role=User.Role.HR,
            must_change_password=False,
        )
        self.mgr_a = User.objects.create_user(
            email='mgr-a@example.com',
            password=self.password,
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
        )
        self.mgr_b = User.objects.create_user(
            email='mgr-b@example.com',
            password=self.password,
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
        )

        self.emp_ops = Employee.objects.create(
            name='Abebe',
            last_name='Kebede',
            department=self.ops,
        )
        self.emp_ops_2 = Employee.objects.create(
            name='Hana',
            last_name='Bekele',
            department=self.ops,
        )
        self.emp_sec = Employee.objects.create(
            name='Dawit',
            last_name='Tadesse',
            department=self.security,
        )

        self.shift_a = Shift.objects.create(
            name='Morning',
            department=self.ops,
            manager=self.mgr_a,
            start_time='08:00:00',
            end_time='16:00:00',
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
            check_in_opens_before=15,
            check_out_opens_after=0,
            session_duration=30,
        )
        self.shift_b = Shift.objects.create(
            name='Night',
            department=self.ops,
            manager=self.mgr_b,
            start_time='22:00:00',
            end_time='06:00:00',
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
            check_in_opens_before=15,
            check_out_opens_after=0,
            session_duration=30,
        )

    def _auth_as(self, user):
        """Authenticate as the given user and attach Bearer credentials."""
        cache.clear()
        res = self.client.post(
            reverse('auth-login'),
            {'email': user.email, 'password': self.password},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {res.data["access"]}')

    def test_shift_permissions_and_manager_scoping(self):
        """Enforce role access and mgr scoping (404 outside managed shifts)."""
        list_url = reverse('shifts-list-create')
        detail_b_url = reverse('shifts-detail', kwargs={'pk': self.shift_b.pk})
        settings_a_url = reverse('shifts-session-settings', kwargs={'pk': self.shift_a.pk})
        settings_b_url = reverse('shifts-session-settings', kwargs={'pk': self.shift_b.pk})

        # Anonymous -> 401
        self.client.credentials()
        self.assertEqual(self.client.get(list_url).status_code, status.HTTP_401_UNAUTHORIZED)

        # Admin -> 403 on all shift routes
        self._auth_as(self.admin_user)
        self.assertEqual(self.client.get(list_url).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post(list_url, {}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.patch(detail_b_url, {}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.patch(settings_a_url, {}, format='json').status_code, status.HTTP_403_FORBIDDEN)

        # mgr_a sees only shift_a, cannot create/edit shifts, gets 404 on shift_b settings
        self._auth_as(self.mgr_a)
        mgr_list = self.client.get(list_url)
        self.assertEqual(mgr_list.status_code, status.HTTP_200_OK)
        self.assertEqual([s['id'] for s in mgr_list.data['results']], [str(self.shift_a.id)])
        self.assertEqual(self.client.post(list_url, {}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.patch(detail_b_url, {'name': 'X'}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.patch(settings_b_url, {'grace_period': 5}, format='json').status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.client.patch(settings_a_url, {'grace_period': 5}, format='json').status_code, status.HTTP_200_OK)

        # HR sees all shifts
        self._auth_as(self.hr_user)
        hr_list = self.client.get(list_url)
        self.assertEqual(hr_list.status_code, status.HTTP_200_OK)
        self.assertEqual(hr_list.data['count'], 2)

    def test_create_shift_validations_night_shift_and_audit(self):
        """Validate manager role/activity, ISO working_days, grace_period, overlap, and night shifts."""
        self._auth_as(self.hr_user)
        url = reverse('shifts-list-create')

        # Valid night shift with default timing settings
        create_res = self.client.post(
            url,
            {
                'name': 'Sec Night',
                'department_id': str(self.security.id),
                'manager_id': str(self.mgr_a.id),
                'start_time': '23:00',
                'end_time': '05:00',
                'working_days': [1, 2, 3, 4, 5],
                'grace_period': 10,
            },
            format='json',
        )
        self.assertEqual(create_res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(create_res.data['is_night_shift'])
        self.assertEqual(create_res.data['check_in_opens_before'], 15)
        self.assertEqual(create_res.data['session_duration'], 30)
        self.assertTrue(Audit.objects.filter(action='shift.created', entity_id=create_res.data['id']).exists())

        base = {
            'name': 'Test',
            'department_id': str(self.ops.id),
            'manager_id': str(self.mgr_a.id),
            'start_time': '08:00',
            'end_time': '16:00',
            'working_days': [1, 2],
            'grace_period': 10,
        }

        # Non-shift_manager and archived manager rejected
        self.assertEqual(self.client.post(url, {**base, 'manager_id': str(self.hr_user.id)}, format='json').status_code, status.HTTP_400_BAD_REQUEST)
        archived_mgr = User.objects.create_user(
            email='arch-mgr@example.com',
            password=self.password,
            role=User.Role.SHIFT_MANAGER,
            archived_at=timezone.now(),
        )
        self.assertEqual(self.client.post(url, {**base, 'manager_id': str(archived_mgr.id)}, format='json').status_code, status.HTTP_400_BAD_REQUEST)

        # start_time == end_time rejected
        self.assertEqual(self.client.post(url, {**base, 'end_time': '08:00'}, format='json').status_code, status.HTTP_400_BAD_REQUEST)

        # Invalid working_days rejected with 400 (empty, duplicate, out of ISO range, non-int/unhashable)
        for bad_days in ([], [1, 1], [0, 1], [1, 8], [[1]], ['1'], [True], [{'d': 1}]):
            self.assertEqual(self.client.post(url, {**base, 'working_days': bad_days}, format='json').status_code, status.HTTP_400_BAD_REQUEST)

        # grace_period >= session_duration - check_in_opens_before rejected on POST
        self.assertEqual(self.client.post(url, {**base, 'grace_period': 15}, format='json').status_code, status.HTTP_400_BAD_REQUEST)

        # in/out overlap within shift cycle rejected
        self.assertEqual(
            self.client.post(
                url,
                {**base, 'end_time': '08:20', 'check_in_opens_before': 15, 'session_duration': 40, 'grace_period': 10},
                format='json',
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        # out close overlapping next consecutive working day's in open rejected
        self.assertEqual(
            self.client.post(
                url,
                {
                    **base,
                    'start_time': '22:00',
                    'end_time': '21:40',
                    'working_days': [1, 2],
                    'check_in_opens_before': 15,
                    'check_out_opens_after': 10,
                    'session_duration': 30,
                    'grace_period': 10,
                },
                format='json',
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        # Duplicate shift name (CI) in same department rejected
        self.assertEqual(self.client.post(url, {**base, 'name': 'morning'}, format='json').status_code, status.HTTP_400_BAD_REQUEST)

    def test_grace_period_enforced_on_patch_and_session_settings(self):
        """Reject invalid grace_period updates on both PATCH /shifts/{id}/ and session-settings."""
        self._auth_as(self.hr_user)
        detail_url = reverse('shifts-detail', kwargs={'pk': self.shift_a.pk})
        settings_url = reverse('shifts-session-settings', kwargs={'pk': self.shift_a.pk})

        self.assertEqual(self.client.patch(detail_url, {'grace_period': 15}, format='json').status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.client.patch(detail_url, {'session_duration': 25}, format='json').status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.client.patch(settings_url, {'check_in_opens_before': 20}, format='json').status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.client.patch(settings_url, {'grace_period': 20}, format='json').status_code, status.HTTP_400_BAD_REQUEST)

        # Valid update writes audit
        ok_res = self.client.patch(
            settings_url,
            {'session_duration': 45, 'grace_period': 20},
            format='json',
        )
        self.assertEqual(ok_res.status_code, status.HTTP_200_OK)
        self.assertTrue(Audit.objects.filter(action='shift.session_settings_updated', entity_id=self.shift_a.id).exists())

    def test_reassignment_validation_transaction_and_overlap_409(self):
        """Enforce next-day start, same-dept, atomic current-end + create, and 409 overlaps."""
        ShiftAssignment.objects.create(
            employee=self.emp_ops,
            shift=self.shift_a,
            start_date=self.today - timedelta(days=5),
            end_date=None,
        )
        self._auth_as(self.hr_user)
        url = reverse('employee-shift-assignments', kwargs={'employee_pk': self.emp_ops.pk})
        tomorrow = self.today + timedelta(days=1)

        # Today rejected (must be tomorrow or later)
        self.assertEqual(
            self.client.post(url, {'shift_id': str(self.shift_b.id), 'start_date': self.today.isoformat()}, format='json').status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        # Cross-department rejected
        sec_shift = Shift.objects.create(
            name='SecDay',
            department=self.security,
            manager=self.mgr_a,
            start_time='08:00',
            end_time='16:00',
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
        )
        self.assertEqual(
            self.client.post(url, {'shift_id': str(sec_shift.id), 'start_date': tomorrow.isoformat()}, format='json').status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        # Valid reassignment ends current assignment at tomorrow - 1 and creates new one
        res = self.client.post(
            url,
            {'shift_id': str(self.shift_b.id), 'start_date': tomorrow.isoformat()},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        old_assignment = ShiftAssignment.objects.get(employee=self.emp_ops, shift=self.shift_a)
        self.assertEqual(old_assignment.end_date, self.today)
        self.assertTrue(Audit.objects.filter(action='shift_assignment.updated', entity_id=old_assignment.id).exists())
        self.assertTrue(Audit.objects.filter(action='shift_assignment.created', entity_id=res.data['id']).exists())

        # Overlapping future assignment returns 409
        overlap_res = self.client.post(
            url,
            {'shift_id': str(self.shift_a.id), 'start_date': (tomorrow + timedelta(days=1)).isoformat()},
            format='json',
        )
        self.assertEqual(overlap_res.status_code, status.HTTP_409_CONFLICT)

        # History endpoint is paginated
        history_res = self.client.get(url)
        self.assertEqual(history_res.status_code, status.HTTP_200_OK)
        self.assertEqual(history_res.data['count'], 2)

    def test_patch_assignment_end_date_only_and_past_locked(self):
        """Allow editing end_date only and lock past assignments with 409."""
        past = ShiftAssignment.objects.create(
            employee=self.emp_ops,
            shift=self.shift_a,
            start_date=self.today - timedelta(days=10),
            end_date=self.today - timedelta(days=2),
        )
        current = ShiftAssignment.objects.create(
            employee=self.emp_ops,
            shift=self.shift_a,
            start_date=self.today,
            end_date=None,
        )
        self._auth_as(self.hr_user)

        self.assertEqual(
            self.client.patch(
                reverse('shift-assignments-detail', kwargs={'pk': past.pk}),
                {'end_date': self.today.isoformat()},
                format='json',
            ).status_code,
            status.HTTP_409_CONFLICT,
        )

        # Non-end_date field rejected
        self.assertEqual(
            self.client.patch(
                reverse('shift-assignments-detail', kwargs={'pk': current.pk}),
                {'start_date': (self.today + timedelta(days=1)).isoformat()},
                format='json',
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        # end_date earlier than today (even when >= start_date) rejected with 400
        started_earlier = ShiftAssignment.objects.create(
            employee=self.emp_ops_2,
            shift=self.shift_a,
            start_date=self.today - timedelta(days=5),
            end_date=None,
        )
        past_end_res = self.client.patch(
            reverse('shift-assignments-detail', kwargs={'pk': started_earlier.pk}),
            {'end_date': (self.today - timedelta(days=1)).isoformat()},
            format='json',
        )
        self.assertEqual(past_end_res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('today', str(past_end_res.data['end_date']))

        # Valid end_date updates (today, future, and null) audited
        ok = self.client.patch(
            reverse('shift-assignments-detail', kwargs={'pk': current.pk}),
            {'end_date': self.today.isoformat()},
            format='json',
        )
        self.assertEqual(ok.status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.client.patch(
                reverse('shift-assignments-detail', kwargs={'pk': current.pk}),
                {'end_date': None},
                format='json',
            ).status_code,
            status.HTTP_200_OK,
        )
        self.assertTrue(Audit.objects.filter(action='shift_assignment.updated', entity_id=current.id).exists())

    def test_department_change_blocked_while_assignments_exist(self):
        """Reject employee and shift department changes (409) when active/future assignments exist."""
        ShiftAssignment.objects.create(
            employee=self.emp_ops,
            shift=self.shift_a,
            start_date=self.today + timedelta(days=1),
            end_date=None,
        )
        self._auth_as(self.hr_user)

        emp_patch = self.client.patch(
            reverse('employees-detail', kwargs={'pk': self.emp_ops.pk}),
            {'department_id': str(self.security.id)},
            format='json',
        )
        self.assertEqual(emp_patch.status_code, status.HTTP_409_CONFLICT)

        shift_patch = self.client.patch(
            reverse('shifts-detail', kwargs={'pk': self.shift_a.pk}),
            {'department_id': str(self.security.id)},
            format='json',
        )
        self.assertEqual(shift_patch.status_code, status.HTTP_409_CONFLICT)

    def test_archive_manager_and_deactivate_manager_employee_return_409(self):
        """Block archiving a user who manages a shift and deactivating their linked employee."""
        self.mgr_a.employee = self.emp_ops
        self.mgr_a.save(update_fields=['employee'])

        self._auth_as(self.admin_user)
        arch_res = self.client.post(reverse('users-archive', kwargs={'pk': self.mgr_a.pk}))
        self.assertEqual(arch_res.status_code, status.HTTP_409_CONFLICT)

        self._auth_as(self.hr_user)
        deact_res = self.client.post(reverse('employees-deactivate', kwargs={'pk': self.emp_ops.pk}))
        self.assertEqual(deact_res.status_code, status.HTTP_409_CONFLICT)

    def test_deactivate_ends_current_assignment_and_deletes_future(self):
        """End current assignment today and delete future assignments on deactivation, both audited."""
        current = ShiftAssignment.objects.create(
            employee=self.emp_ops,
            shift=self.shift_a,
            start_date=self.today - timedelta(days=3),
            end_date=self.today + timedelta(days=2),
        )
        future = ShiftAssignment.objects.create(
            employee=self.emp_ops,
            shift=self.shift_b,
            start_date=self.today + timedelta(days=5),
            end_date=None,
        )
        future_id = future.id

        self._auth_as(self.hr_user)
        res = self.client.post(reverse('employees-deactivate', kwargs={'pk': self.emp_ops.pk}))
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        current.refresh_from_db()
        self.assertEqual(current.end_date, self.today)
        self.assertFalse(ShiftAssignment.objects.filter(pk=future_id).exists())
        self.assertTrue(Audit.objects.filter(action='shift_assignment.updated', entity_id=current.id).exists())
        self.assertTrue(Audit.objects.filter(action='shift_assignment.deleted', entity_id=future_id).exists())

    def test_manager_employee_list_scope_fields_and_shift_filter(self):
        """Let mgr list only employees assigned to managed shifts with restricted fields and 404 outside scope."""
        ShiftAssignment.objects.create(
            employee=self.emp_ops,
            shift=self.shift_a,
            start_date=self.today,
            end_date=None,
        )
        ShiftAssignment.objects.create(
            employee=self.emp_ops_2,
            shift=self.shift_b,
            start_date=self.today + timedelta(days=1),
            end_date=None,
        )

        self._auth_as(self.mgr_a)
        list_url = reverse('employees-list-create')
        res = self.client.get(list_url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual([e['id'] for e in res.data['results']], [str(self.emp_ops.id)])
        self.assertEqual(
            set(res.data['results'][0].keys()),
            {'id', 'name', 'last_name', 'department_id', 'department_name'},
        )

        # Managed shift filter works; unmanaged shift returns 404
        ok_filter = self.client.get(list_url, {'shift': str(self.shift_a.id)})
        self.assertEqual(ok_filter.status_code, status.HTTP_200_OK)
        self.assertEqual([e['id'] for e in ok_filter.data['results']], [str(self.emp_ops.id)])
        self.assertEqual(self.client.get(list_url, {'shift': str(self.shift_b.id)}).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.client.get(list_url, {'shift': str(uuid.uuid4())}).status_code, status.HTTP_404_NOT_FOUND)


class ShiftTimingConcurrencyTests(TransactionTestCase):
    """Verify Shift row locking serializes concurrent session-settings and shift-detail edits."""

    def test_concurrent_session_settings_versus_end_time_prevents_overlap(self):
        """Race session_duration=70 against end_time=08:50 on a 08:00-09:00 shift; only one may succeed."""
        dept = Department.objects.create(name='Ops')
        hr_user = User.objects.create_user(
            email='timing-race-hr@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.HR,
            must_change_password=False,
        )
        manager = User.objects.create_user(
            email='timing-race-mgr@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
        )
        shift = Shift.objects.create(
            name='Short',
            department=dept,
            manager=manager,
            start_time='08:00:00',
            end_time='09:00:00',
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
            check_in_opens_before=15,
            check_out_opens_after=0,
            session_duration=30,
        )

        settings_url = reverse('shifts-session-settings', kwargs={'pk': shift.pk})
        detail_url = reverse('shifts-detail', kwargs={'pk': shift.pk})

        barrier = threading.Barrier(2)
        outcomes: dict[str, int] = {}
        outcomes_lock = threading.Lock()

        def run_settings():
            """Patch session_duration to 70 minutes concurrently after hitting the barrier."""
            close_old_connections()
            client = APIClient()
            client.force_authenticate(user=hr_user)
            try:
                barrier.wait(timeout=5)
                res = client.patch(settings_url, {'session_duration': 70}, format='json')
                with outcomes_lock:
                    outcomes['settings'] = res.status_code
            finally:
                connection.close()

        def run_detail():
            """Patch end_time to 08:50 concurrently after hitting the barrier."""
            close_old_connections()
            client = APIClient()
            client.force_authenticate(user=hr_user)
            try:
                barrier.wait(timeout=5)
                res = client.patch(detail_url, {'end_time': '08:50:00'}, format='json')
                with outcomes_lock:
                    outcomes['detail'] = res.status_code
            finally:
                connection.close()

        t1 = threading.Thread(target=run_settings)
        t2 = threading.Thread(target=run_detail)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertIn(
            (outcomes['settings'], outcomes['detail']),
            (
                (status.HTTP_200_OK, status.HTTP_400_BAD_REQUEST),
                (status.HTTP_400_BAD_REQUEST, status.HTTP_200_OK),
            ),
        )
        shift.refresh_from_db()
        validate_shift_timing(
            start_time=shift.start_time,
            end_time=shift.end_time,
            working_days=shift.working_days,
            grace_period=shift.grace_period,
            check_in_opens_before=shift.check_in_opens_before,
            check_out_opens_after=shift.check_out_opens_after,
            session_duration=shift.session_duration,
        )
