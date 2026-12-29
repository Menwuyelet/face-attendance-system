"""API tests for leave endpoints, role scoping, self-leave bans, past leave, and auditing."""

import uuid
from datetime import time, timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from accounts.models import Department, Employee
from audit.models import Audit
from leaves.models import Leave
from shifts.models import ManagerSubstitution, Shift, ShiftAssignment
from shifts.services import org_today

User = get_user_model()

TEST_CACHE_SETTINGS = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'leaves-test-cache',
    }
}


@override_settings(CACHES=TEST_CACHE_SETTINGS)
class LeaveAPITests(APITestCase):
    """Verify leave CRUD, role checks, scoping (with substitutions), self-leave, and audits."""

    def setUp(self):
        """Seed roles, departments, employees, shifts, and assignments."""
        cache.clear()
        self.password = 'Str0ng!Passphrase#2026'
        self.today = org_today()
        self.ops = Department.objects.create(name='Operations')
        self.security = Department.objects.create(name='Security')

        self.emp_mgr_a = Employee.objects.create(
            name='Manager',
            last_name='Alpha',
            department=self.ops,
        )
        self.emp_a = Employee.objects.create(
            name='Abebe',
            last_name='Kebede',
            department=self.ops,
        )
        self.emp_b = Employee.objects.create(
            name='Hana',
            last_name='Tadesse',
            department=self.ops,
        )
        self.emp_deactivated = Employee.objects.create(
            name='Former',
            last_name='Worker',
            department=self.ops,
            deactivated_at=timezone.now(),
        )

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
            employee=self.emp_mgr_a,
            must_change_password=False,
        )
        self.mgr_b = User.objects.create_user(
            email='mgr-b@example.com',
            password=self.password,
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
        )

        self.shift_a = Shift.objects.create(
            name='Morning',
            department=self.ops,
            manager=self.mgr_a,
            start_time=time(8, 0),
            end_time=time(16, 0),
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
        )
        self.shift_b = Shift.objects.create(
            name='Night',
            department=self.ops,
            manager=self.mgr_b,
            start_time=time(22, 0),
            end_time=time(6, 0),
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
        )

        ShiftAssignment.objects.create(
            employee=self.emp_mgr_a,
            shift=self.shift_a,
            start_date=self.today - timedelta(days=5),
            end_date=None,
        )
        ShiftAssignment.objects.create(
            employee=self.emp_a,
            shift=self.shift_a,
            start_date=self.today - timedelta(days=5),
            end_date=None,
        )
        ShiftAssignment.objects.create(
            employee=self.emp_b,
            shift=self.shift_b,
            start_date=self.today - timedelta(days=5),
            end_date=None,
        )

    def _auth_as(self, user):
        """Authenticate the test client as user."""
        cache.clear()
        self.client.force_authenticate(user=user)

    def test_admin_denied_on_all_leave_endpoints(self):
        """Deny system_admin (403) on GET, POST, PATCH, and DELETE /leaves/."""
        leave = Leave.objects.create(
            employee=self.emp_a,
            start_date=self.today + timedelta(days=2),
            end_date=self.today + timedelta(days=3),
            reason='Annual leave',
        )
        list_url = reverse('leaves-list-create')
        detail_url = reverse('leaves-detail', kwargs={'pk': leave.pk})

        self._auth_as(self.admin_user)
        self.assertEqual(self.client.get(list_url).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            self.client.post(
                list_url,
                {
                    'employee_id': str(self.emp_a.id),
                    'start_date': (self.today + timedelta(days=10)).isoformat(),
                    'end_date': (self.today + timedelta(days=11)).isoformat(),
                    'reason': 'Annual leave',
                },
                format='json',
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.patch(detail_url, {'reason': 'Changed'}, format='json').status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(self.client.delete(detail_url).status_code, status.HTTP_403_FORBIDDEN)

    def test_hr_crud_filters_pagination_and_audit(self):
        """Allow HR to create, list with filters/pagination, edit, and delete leave with audits."""
        self._auth_as(self.hr_user)
        list_url = reverse('leaves-list-create')

        # Create leave for emp_a (today..+2) and emp_b (+5..+7).
        res_a = self.client.post(
            list_url,
            {
                'employee_id': str(self.emp_a.id),
                'start_date': self.today.isoformat(),
                'end_date': (self.today + timedelta(days=2)).isoformat(),
                'reason': '  Sick leave  ',
            },
            format='json',
        )
        self.assertEqual(res_a.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res_a.data['reason'], 'Sick leave')
        self.assertEqual(res_a.data['employee_name'], 'Abebe Kebede')
        leave_a_id = uuid.UUID(res_a.data['id'])
        self.assertTrue(
            Audit.objects.filter(
                action='leave.created',
                entity_type='leave',
                entity_id=leave_a_id,
                reason='Sick leave',
            ).exists()
        )

        res_b = self.client.post(
            list_url,
            {
                'employee_id': str(self.emp_b.id),
                'start_date': (self.today + timedelta(days=5)).isoformat(),
                'end_date': (self.today + timedelta(days=7)).isoformat(),
                'reason': 'Family event',
            },
            format='json',
        )
        self.assertEqual(res_b.status_code, status.HTTP_201_CREATED)

        # Inclusive overlap returns 409.
        overlap = self.client.post(
            list_url,
            {
                'employee_id': str(self.emp_a.id),
                'start_date': (self.today + timedelta(days=2)).isoformat(),
                'end_date': (self.today + timedelta(days=4)).isoformat(),
                'reason': 'Overlap',
            },
            format='json',
        )
        self.assertEqual(overlap.status_code, status.HTTP_409_CONFLICT)

        # Filters: employee, shift, start_date/end_date overlap, pagination envelope.
        all_listed = self.client.get(f'{list_url}?page=1&page_size=1')
        self.assertEqual(all_listed.status_code, status.HTTP_200_OK)
        self.assertEqual(all_listed.data['count'], 2)
        self.assertEqual(len(all_listed.data['results']), 1)

        by_emp = self.client.get(f'{list_url}?employee={self.emp_a.id}')
        self.assertEqual([item['id'] for item in by_emp.data['results']], [res_a.data['id']])

        by_shift = self.client.get(f'{list_url}?shift={self.shift_b.id}')
        self.assertEqual([item['id'] for item in by_shift.data['results']], [res_b.data['id']])

        by_range = self.client.get(
            f'{list_url}?start_date={(self.today + timedelta(days=2)).isoformat()}'
            f'&end_date={(self.today + timedelta(days=4)).isoformat()}'
        )
        self.assertEqual([item['id'] for item in by_range.data['results']], [res_a.data['id']])

        bad_range = self.client.get(
            f'{list_url}?start_date={(self.today + timedelta(days=5)).isoformat()}'
            f'&end_date={(self.today + timedelta(days=1)).isoformat()}'
        )
        self.assertEqual(bad_range.status_code, status.HTTP_400_BAD_REQUEST)

        # PATCH edits start_date, end_date, reason (audits leave.updated).
        detail_a_url = reverse('leaves-detail', kwargs={'pk': leave_a_id})
        patched = self.client.patch(
            detail_a_url,
            {'end_date': (self.today + timedelta(days=3)).isoformat(), 'reason': 'Extended'},
            format='json',
        )
        self.assertEqual(patched.status_code, status.HTTP_200_OK)
        self.assertEqual(patched.data['end_date'], (self.today + timedelta(days=3)).isoformat())
        self.assertTrue(
            Audit.objects.filter(
                action='leave.updated',
                entity_id=leave_a_id,
                reason='Extended',
            ).exists()
        )

        # Disallow changing employee_id or blank reason on PATCH.
        self.assertEqual(
            self.client.patch(detail_a_url, {'employee_id': str(self.emp_b.id)}, format='json').status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.patch(detail_a_url, {'reason': '   '}, format='json').status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        # PATCH overlap returns 409.
        Leave.objects.create(
            employee=self.emp_a,
            start_date=self.today + timedelta(days=10),
            end_date=self.today + timedelta(days=12),
            reason='Second leave',
        )
        self.assertEqual(
            self.client.patch(
                detail_a_url,
                {'end_date': (self.today + timedelta(days=10)).isoformat()},
                format='json',
            ).status_code,
            status.HTTP_409_CONFLICT,
        )

        # DELETE today/future leave succeeds without reason and audits leave.deleted.
        deleted = self.client.delete(detail_a_url)
        self.assertEqual(deleted.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Leave.objects.filter(pk=leave_a_id).exists())
        self.assertTrue(
            Audit.objects.filter(action='leave.deleted', entity_id=leave_a_id).exists()
        )

    def test_manager_scope_substitution_and_self_leave_rules(self):
        """Scope mgr strictly to managed shifts (including substitutions) and block self-leave."""
        leave_a = Leave.objects.create(
            employee=self.emp_a,
            start_date=self.today + timedelta(days=1),
            end_date=self.today + timedelta(days=2),
            reason='Annual',
        )
        leave_b = Leave.objects.create(
            employee=self.emp_b,
            start_date=self.today + timedelta(days=1),
            end_date=self.today + timedelta(days=2),
            reason='Personal',
        )
        leave_self = Leave.objects.create(
            employee=self.emp_mgr_a,
            start_date=self.today + timedelta(days=1),
            end_date=self.today + timedelta(days=2),
            reason='HR recorded',
        )
        list_url = reverse('leaves-list-create')

        # mgr_a sees emp_a only (NOT emp_b and NOT their own leave).
        self._auth_as(self.mgr_a)
        listed = self.client.get(list_url)
        self.assertEqual(listed.status_code, status.HTTP_200_OK)
        self.assertEqual([item['id'] for item in listed.data['results']], [str(leave_a.id)])
        self.assertEqual(
            self.client.get(f'{list_url}?shift={self.shift_b.id}').status_code,
            status.HTTP_404_NOT_FOUND,
        )

        # mgr_a gets 404 on emp_b leave (POST, PATCH, DELETE).
        self.assertEqual(
            self.client.post(
                list_url,
                {
                    'employee_id': str(self.emp_b.id),
                    'start_date': (self.today + timedelta(days=5)).isoformat(),
                    'end_date': (self.today + timedelta(days=6)).isoformat(),
                    'reason': 'Out of scope',
                },
                format='json',
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.patch(
                reverse('leaves-detail', kwargs={'pk': leave_b.pk}),
                {'reason': 'Nope'},
                format='json',
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.delete(reverse('leaves-detail', kwargs={'pk': leave_b.pk})).status_code,
            status.HTTP_404_NOT_FOUND,
        )

        # mgr_a gets 403 trying to create, edit, or delete their own leave.
        self.assertEqual(
            self.client.post(
                list_url,
                {
                    'employee_id': str(self.emp_mgr_a.id),
                    'start_date': (self.today + timedelta(days=5)).isoformat(),
                    'end_date': (self.today + timedelta(days=6)).isoformat(),
                    'reason': 'Self',
                },
                format='json',
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.patch(
                reverse('leaves-detail', kwargs={'pk': leave_self.pk}),
                {'reason': 'Self edit'},
                format='json',
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.delete(reverse('leaves-detail', kwargs={'pk': leave_self.pk})).status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Add an active substitution transferring shift_a from mgr_a to mgr_b today.
        ManagerSubstitution.objects.create(
            shift=self.shift_a,
            substitute=self.mgr_b,
            start_date=self.today,
            end_date=self.today + timedelta(days=2),
            created_by=self.hr_user,
        )

        # mgr_a loses access (404) to shift_a leave while substituted out.
        self.assertEqual(self.client.get(list_url).data['results'], [])
        self.assertEqual(
            self.client.patch(
                reverse('leaves-detail', kwargs={'pk': leave_a.pk}),
                {'reason': 'Blocked'},
                format='json',
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )

        # mgr_b gains access to emp_a and emp_mgr_a leave via substitution.
        self._auth_as(self.mgr_b)
        b_ids = {item['id'] for item in self.client.get(list_url).data['results']}
        self.assertEqual(b_ids, {str(leave_a.id), str(leave_b.id), str(leave_self.id)})
        self.assertEqual(
            self.client.patch(
                reverse('leaves-detail', kwargs={'pk': leave_a.pk}),
                {'reason': 'Substitute edit'},
                format='json',
            ).status_code,
            status.HTTP_200_OK,
        )

    def test_past_leave_and_deactivated_employee_and_uuid_validation(self):
        """Allow past leave with audit/reason, block deactivated employees (409), enforce UUID strings (400)."""
        self._auth_as(self.hr_user)
        list_url = reverse('leaves-list-create')

        # Past leave create succeeds with reason and audits reason.
        past_res = self.client.post(
            list_url,
            {
                'employee_id': str(self.emp_a.id),
                'start_date': (self.today - timedelta(days=4)).isoformat(),
                'end_date': (self.today - timedelta(days=2)).isoformat(),
                'reason': 'Retroactive sick note',
            },
            format='json',
        )
        self.assertEqual(past_res.status_code, status.HTTP_201_CREATED)
        past_id = uuid.UUID(past_res.data['id'])
        past_url = reverse('leaves-detail', kwargs={'pk': past_id})
        self.assertTrue(
            Audit.objects.filter(
                action='leave.created',
                entity_id=past_id,
                reason='Retroactive sick note',
            ).exists()
        )

        # Past leave DELETE requires reason (400 without, 204 with).
        self.assertEqual(self.client.delete(past_url).status_code, status.HTTP_400_BAD_REQUEST)
        deleted = self.client.delete(f'{past_url}?reason=Entered%20in%20error')
        self.assertEqual(deleted.status_code, status.HTTP_204_NO_CONTENT)
        self.assertTrue(
            Audit.objects.filter(
                action='leave.deleted',
                entity_id=past_id,
                reason='Entered in error',
            ).exists()
        )

        # Deactivated employee returns 409 on POST, PATCH, and DELETE.
        existing_deactivated_leave = Leave.objects.create(
            employee=self.emp_deactivated,
            start_date=self.today + timedelta(days=2),
            end_date=self.today + timedelta(days=4),
            reason='Historical leave',
        )
        self.assertEqual(
            self.client.post(
                list_url,
                {
                    'employee_id': str(self.emp_deactivated.id),
                    'start_date': (self.today + timedelta(days=10)).isoformat(),
                    'end_date': (self.today + timedelta(days=12)).isoformat(),
                    'reason': 'Invalid',
                },
                format='json',
            ).status_code,
            status.HTTP_409_CONFLICT,
        )
        deact_url = reverse('leaves-detail', kwargs={'pk': existing_deactivated_leave.pk})
        self.assertEqual(
            self.client.patch(deact_url, {'reason': 'Edit'}, format='json').status_code,
            status.HTTP_409_CONFLICT,
        )
        self.assertEqual(self.client.delete(deact_url).status_code, status.HTTP_409_CONFLICT)

        # employee_id must be a valid UUID string.
        for bad_value in (None, 123, True, [str(self.emp_a.id)], {'id': str(self.emp_a.id)}, 'not-a-uuid', ''):
            with self.subTest(bad_value=bad_value):
                res = self.client.post(
                    list_url,
                    {
                        'employee_id': bad_value,
                        'start_date': (self.today + timedelta(days=1)).isoformat(),
                        'end_date': (self.today + timedelta(days=2)).isoformat(),
                        'reason': 'Bad id',
                    },
                    format='json',
                )
                self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
