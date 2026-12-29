"""Tests for department/employee endpoints, role permissions, auditing, and pagination."""

import uuid

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken

from accounts.models import Department, Employee
from audit.models import Audit

User = get_user_model()

TEST_CACHE_SETTINGS = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'dept-emp-test-cache',
    }
}


@override_settings(CACHES=TEST_CACHE_SETTINGS)
class DepartmentAndEmployeeAPITests(APITestCase):
    """Verify department/employee API endpoints, role permissions, filters, and auditing."""

    def setUp(self):
        """Seed users for each role, departments, and active/deactivated employees."""
        cache.clear()
        self.password = 'Str0ng!Passphrase#2026'
        self.ops = Department.objects.create(name='Operations')
        self.security = Department.objects.create(name='Security')
        self.active_emp = Employee.objects.create(
            name='Abebe',
            last_name='Kebede',
            department=self.ops,
        )
        self.inactive_emp = Employee.objects.create(
            name='Sara',
            last_name='Tesfaye',
            department=self.security,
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
        self.manager_user = User.objects.create_user(
            email='manager@example.com',
            password=self.password,
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
        )

    def _auth_as(self, user):
        """Authenticate as the given user via login endpoint."""
        cache.clear()
        res = self.client.post(
            reverse('auth-login'),
            {'email': user.email, 'password': self.password},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {res.data["access"]}')

    def test_department_permissions_and_crud(self):
        """Allow all roles to list departments and restrict create/rename to HR."""
        list_url = reverse('departments-list-create')
        detail_url = reverse('departments-detail', kwargs={'pk': self.ops.pk})

        # Anonymous -> 401
        self.client.credentials()
        self.assertEqual(self.client.get(list_url).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self.client.post(list_url, {'name': 'Finance'}, format='json').status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self.client.patch(detail_url, {'name': 'Ops'}, format='json').status_code, status.HTTP_401_UNAUTHORIZED)

        # Flagged user -> 403
        flagged = User.objects.create_user(
            email='flagged-hr@example.com',
            password=self.password,
            role=User.Role.HR,
            must_change_password=True,
        )
        self._auth_as(flagged)
        self.assertEqual(self.client.get(list_url).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post(list_url, {'name': 'Finance'}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.patch(detail_url, {'name': 'Ops'}, format='json').status_code, status.HTTP_403_FORBIDDEN)

        # Admin and mgr can list, cannot create or rename
        for user in (self.admin_user, self.manager_user):
            self._auth_as(user)
            res = self.client.get(list_url)
            self.assertEqual(res.status_code, status.HTTP_200_OK)
            self.assertEqual(res.data['count'], 2)
            self.assertEqual(self.client.post(list_url, {'name': 'Finance'}, format='json').status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(self.client.patch(detail_url, {'name': 'Ops'}, format='json').status_code, status.HTTP_403_FORBIDDEN)

        # HR can list, create, and rename (with audits)
        self._auth_as(self.hr_user)
        self.assertEqual(self.client.get(list_url).status_code, status.HTTP_200_OK)

        create_res = self.client.post(list_url, {'name': '  Finance  '}, format='json')
        self.assertEqual(create_res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(create_res.data['name'], 'Finance')
        created_entry = Audit.objects.get(action='department.created', entity_id=create_res.data['id'])
        self.assertEqual(created_entry.actor, self.hr_user)
        self.assertEqual(created_entry.new_value, {'name': 'Finance'})

        rename_res = self.client.patch(detail_url, {'name': 'operations'}, format='json')
        self.assertEqual(rename_res.status_code, status.HTTP_200_OK)
        self.assertEqual(rename_res.data['name'], 'operations')
        updated_entry = Audit.objects.get(action='department.updated', entity_id=self.ops.id)
        self.assertEqual(updated_entry.old_value, {'name': 'Operations'})
        self.assertEqual(updated_entry.new_value, {'name': 'operations'})

    def test_department_name_case_insensitive_uniqueness(self):
        """Reject case-variant duplicate department names at API and DB levels."""
        self._auth_as(self.hr_user)
        dup_create = self.client.post(
            reverse('departments-list-create'),
            {'name': 'OPERATIONS'},
            format='json',
        )
        self.assertEqual(dup_create.status_code, status.HTTP_400_BAD_REQUEST)

        dup_rename = self.client.patch(
            reverse('departments-detail', kwargs={'pk': self.security.pk}),
            {'name': 'oPeRaTiOnS'},
            format='json',
        )
        self.assertEqual(dup_rename.status_code, status.HTTP_400_BAD_REQUEST)

        # DB-level functional constraint rejects bypasses of save() / serializers.
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Department.objects.bulk_create([Department(name='OPERATIONS')])

    def test_employee_list_fields_and_permissions_by_role(self):
        """Verify exact response fields for admin vs HR, and deny mgr/anon/flagged users."""
        list_url = reverse('employees-list-create')

        # Anonymous -> 401
        self.client.credentials()
        self.assertEqual(self.client.get(list_url).status_code, status.HTTP_401_UNAUTHORIZED)

        # Manager -> 200 with empty list when they manage no shifts
        self._auth_as(self.manager_user)
        mgr_res = self.client.get(list_url)
        self.assertEqual(mgr_res.status_code, status.HTTP_200_OK)
        self.assertEqual(mgr_res.data['count'], 0)

        # Admin sees ONLY id, name, last_name, department_id, department_name
        self._auth_as(self.admin_user)
        admin_res = self.client.get(list_url)
        self.assertEqual(admin_res.status_code, status.HTTP_200_OK)
        self.assertEqual(admin_res.data['count'], 2)
        for item in admin_res.data['results']:
            self.assertEqual(
                set(item.keys()),
                {'id', 'name', 'last_name', 'department_id', 'department_name'},
            )

        # HR sees full employee representation
        self._auth_as(self.hr_user)
        hr_res = self.client.get(list_url)
        self.assertEqual(hr_res.status_code, status.HTTP_200_OK)
        for item in hr_res.data['results']:
            self.assertEqual(
                set(item.keys()),
                {
                    'id',
                    'name',
                    'last_name',
                    'department_id',
                    'department_name',
                    'consent_date',
                    'deactivated_at',
                },
            )

    def test_employee_list_filters_and_validation(self):
        """Filter employees by department and active status, rejecting invalid values."""
        list_url = reverse('employees-list-create')
        self._auth_as(self.hr_user)

        by_dept = self.client.get(list_url, {'department': str(self.ops.id)})
        self.assertEqual(by_dept.status_code, status.HTTP_200_OK)
        self.assertEqual([e['id'] for e in by_dept.data['results']], [str(self.active_emp.id)])

        active_only = self.client.get(list_url, {'active': 'true'})
        self.assertEqual(active_only.status_code, status.HTTP_200_OK)
        self.assertEqual([e['id'] for e in active_only.data['results']], [str(self.active_emp.id)])

        inactive_only = self.client.get(list_url, {'active': 'false'})
        self.assertEqual(inactive_only.status_code, status.HTTP_200_OK)
        self.assertEqual([e['id'] for e in inactive_only.data['results']], [str(self.inactive_emp.id)])

        self.assertEqual(self.client.get(list_url, {'department': 'not-a-uuid'}).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.client.get(list_url, {'active': 'maybe'}).status_code, status.HTTP_400_BAD_REQUEST)

    def test_employee_hr_only_mutations_and_audit(self):
        """Restrict create, detail, edit, and deactivate to HR and record audit entries."""
        list_url = reverse('employees-list-create')
        detail_url = reverse('employees-detail', kwargs={'pk': self.active_emp.pk})
        deactivate_url = reverse('employees-deactivate', kwargs={'pk': self.active_emp.pk})

        # Admin and manager denied on create, detail, edit, deactivate
        for user in (self.admin_user, self.manager_user):
            self._auth_as(user)
            self.assertEqual(
                self.client.post(
                    list_url,
                    {'name': 'Hana', 'last_name': 'Bekele', 'department_id': str(self.ops.id)},
                    format='json',
                ).status_code,
                status.HTTP_403_FORBIDDEN,
            )
            self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(self.client.patch(detail_url, {'name': 'Updated'}, format='json').status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(self.client.post(deactivate_url).status_code, status.HTTP_403_FORBIDDEN)

        # HR creates, views, edits, and deactivates
        self._auth_as(self.hr_user)
        create_res = self.client.post(
            list_url,
            {'name': '  Hana ', 'last_name': ' Bekele  ', 'department_id': str(self.ops.id)},
            format='json',
        )
        self.assertEqual(create_res.status_code, status.HTTP_201_CREATED)
        new_id = create_res.data['id']
        self.assertEqual(create_res.data['name'], 'Hana')
        self.assertEqual(create_res.data['last_name'], 'Bekele')
        self.assertTrue(Audit.objects.filter(action='employee.created', entity_id=new_id, actor=self.hr_user).exists())

        new_detail_url = reverse('employees-detail', kwargs={'pk': new_id})
        self.assertEqual(self.client.get(new_detail_url).status_code, status.HTTP_200_OK)

        patch_res = self.client.patch(
            new_detail_url,
            {'department_id': str(self.security.id)},
            format='json',
        )
        self.assertEqual(patch_res.status_code, status.HTTP_200_OK)
        self.assertEqual(patch_res.data['department_id'], str(self.security.id))
        updated_audit = Audit.objects.get(action='employee.updated', entity_id=new_id)
        self.assertEqual(updated_audit.old_value['department_id'], str(self.ops.id))
        self.assertEqual(updated_audit.new_value['department_id'], str(self.security.id))

        new_deactivate_url = reverse('employees-deactivate', kwargs={'pk': new_id})
        deact_res = self.client.post(new_deactivate_url)
        self.assertEqual(deact_res.status_code, status.HTTP_200_OK)
        self.assertIsNotNone(deact_res.data['deactivated_at'])
        self.assertTrue(Audit.objects.filter(action='employee.deactivated', entity_id=new_id, actor=self.hr_user).exists())

        # Already deactivated -> 409; missing -> 404
        self.assertEqual(self.client.post(new_deactivate_url).status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(
            self.client.post(reverse('employees-deactivate', kwargs={'pk': uuid.uuid4()})).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_deactivate_employee_archives_linked_user_and_revokes_tokens(self):
        """Deactivating an employee archives their active user, revokes tokens, and audits both."""
        self.manager_user.employee = self.active_emp
        self.manager_user.save(update_fields=['employee'])

        cache.clear()
        login_res = self.client.post(
            reverse('auth-login'),
            {'email': self.manager_user.email, 'password': self.password},
            format='json',
        )
        self.assertEqual(login_res.status_code, status.HTTP_200_OK)
        mgr_access = login_res.data['access']
        mgr_refresh = login_res.data['refresh']

        self._auth_as(self.hr_user)
        res = self.client.post(reverse('employees-deactivate', kwargs={'pk': self.active_emp.pk}))
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        self.manager_user.refresh_from_db()
        self.active_emp.refresh_from_db()
        self.assertIsNotNone(self.active_emp.deactivated_at)
        self.assertEqual(self.manager_user.archived_at, self.active_emp.deactivated_at)
        self.assertEqual(BlacklistedToken.objects.filter(token__user=self.manager_user).count(), 1)

        # Existing access and refresh tokens stop working
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {mgr_access}')
        self.assertEqual(self.client.get(reverse('me')).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(
            self.client.post(reverse('auth-refresh'), {'refresh': mgr_refresh}, format='json').status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        # Separate audit entries for both employee deactivation and user archival
        emp_audit = Audit.objects.get(action='employee.deactivated', entity_id=self.active_emp.id)
        self.assertEqual(emp_audit.actor, self.hr_user)
        user_audit = Audit.objects.get(action='user.archived', entity_id=self.manager_user.id)
        self.assertEqual(user_audit.actor, self.hr_user)
        self.assertEqual(user_audit.entity_type, 'user')

    def test_deactivate_employee_skips_already_archived_linked_user(self):
        """Leave an already-archived linked user untouched with no duplicate user.archived audit."""
        original_archived_at = timezone.now() - timezone.timedelta(days=2)
        self.manager_user.employee = self.active_emp
        self.manager_user.archived_at = original_archived_at
        self.manager_user.save(update_fields=['employee', 'archived_at'])

        self._auth_as(self.hr_user)
        res = self.client.post(reverse('employees-deactivate', kwargs={'pk': self.active_emp.pk}))
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        self.manager_user.refresh_from_db()
        self.assertEqual(self.manager_user.archived_at, original_archived_at)
        self.assertTrue(Audit.objects.filter(action='employee.deactivated', entity_id=self.active_emp.id).exists())
        self.assertFalse(Audit.objects.filter(action='user.archived', entity_id=self.manager_user.id).exists())

    def test_pagination_defaults_and_caps_on_list_endpoints(self):
        """Apply default page_size=50, custom page_size, page=2, and max cap=100 across lists."""
        # Seed 105+ items per resource for real pagination checks.
        Department.objects.bulk_create([Department(name=f'Dept {i:03d}') for i in range(105)])
        Employee.objects.bulk_create(
            [Employee(name=f'Emp{i:03d}', last_name='Test', department=self.ops) for i in range(105)]
        )
        User.objects.bulk_create(
            [
                User(email=f'u{i:03d}@example.com', password='x', role=User.Role.SHIFT_MANAGER)
                for i in range(105)
            ]
        )

        self._auth_as(self.admin_user)
        for url in (
            reverse('users-list-create'),
            reverse('departments-list-create'),
            reverse('employees-list-create'),
        ):
            default_res = self.client.get(url)
            self.assertEqual(default_res.status_code, status.HTTP_200_OK)
            self.assertEqual(set(default_res.data.keys()), {'count', 'next', 'previous', 'results'})
            self.assertEqual(len(default_res.data['results']), 50)
            self.assertIsNotNone(default_res.data['next'])
            self.assertIsNone(default_res.data['previous'])

            page2_res = self.client.get(url, {'page': 2})
            self.assertEqual(page2_res.status_code, status.HTTP_200_OK)
            self.assertEqual(len(page2_res.data['results']), 50)
            self.assertIsNotNone(page2_res.data['previous'])

            custom_res = self.client.get(url, {'page_size': 10})
            self.assertEqual(custom_res.status_code, status.HTTP_200_OK)
            self.assertEqual(len(custom_res.data['results']), 10)

            capped_res = self.client.get(url, {'page_size': 500})
            self.assertEqual(capped_res.status_code, status.HTTP_200_OK)
            self.assertEqual(len(capped_res.data['results']), 100)
