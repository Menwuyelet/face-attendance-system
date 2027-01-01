"""Tests for admin-only user management endpoints and audit entries."""

import threading
import uuid

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import close_old_connections, connection
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken

from accounts.models import Department, Employee
from audit.models import Audit

User = get_user_model()

TEST_CACHE_SETTINGS = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'users-test-cache',
    }
}


@override_settings(CACHES=TEST_CACHE_SETTINGS)
class UserManagementAPITests(APITestCase):
    """Verify user CRUD/lifecycle endpoints, role enforcement, token revocation, and auditing."""

    def setUp(self):
        """Create users for each role and a department with active/deactivated employees."""
        cache.clear()
        self.password = 'Str0ng!Passphrase#2026'
        self.department = Department.objects.create(name='Operations')
        self.employee = Employee.objects.create(
            name='Abebe',
            last_name='Kebede',
            department=self.department,
        )
        self.deactivated_employee = Employee.objects.create(
            name='Sara',
            last_name='Tesfaye',
            department=self.department,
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

    def _login(self, email: str, password: str):
        """Authenticate via POST /api/v1/auth/login/."""
        return self.client.post(
            reverse('auth-login'),
            {'email': email, 'password': password},
            format='json',
        )

    def _auth_as(self, user):
        """Attach a valid Bearer access token for the given user."""
        cache.clear()
        login_res = self._login(user.email, self.password)
        self.assertEqual(login_res.status_code, status.HTTP_200_OK)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {login_res.data["access"]}')
        return login_res.data

    def _assert_no_secrets_in_audit(self, entry: Audit, raw_password: str | None = None):
        """Ensure an audit entry contains no password, hash, or token values."""
        serialized = repr((entry.old_value, entry.new_value, entry.reason))
        for forbidden in ('password_hash', 'access', 'refresh'):
            self.assertNotIn(forbidden, serialized)
        if raw_password is not None:
            self.assertNotIn(raw_password, serialized)

    def test_anonymous_and_non_admin_roles_are_denied(self):
        """Reject anonymous (401), hr/mgr (403), and flagged admin (403) on all user routes."""
        flagged_admin = User.objects.create_user(
            email='flagged-admin@example.com',
            password=self.password,
            role=User.Role.SYSTEM_ADMIN,
            must_change_password=True,
        )
        calls = [
            ('get', reverse('users-list-create'), None),
            ('post', reverse('users-list-create'), {'email': 'new@example.com', 'role': 'hr'}),
            ('post', reverse('users-archive', kwargs={'pk': self.hr_user.pk}), None),
            ('post', reverse('users-unarchive', kwargs={'pk': self.hr_user.pk}), None),
            ('post', reverse('users-reset-password', kwargs={'pk': self.hr_user.pk}), None),
        ]

        # Anonymous -> 401
        self.client.credentials()
        for method, url, body in calls:
            res = getattr(self.client, method)(url, body, format='json')
            self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED, f'anon {method} {url}')

        # Non-admin roles and flagged admin -> 403
        for user in (self.hr_user, self.manager_user, flagged_admin):
            self._auth_as(user)
            for method, url, body in calls:
                res = getattr(self.client, method)(url, body, format='json')
                self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN, f'{user.email} {method} {url}')

    def test_list_users_returns_expected_fields_without_credentials(self):
        """Return only safe user fields from GET /api/v1/users/."""
        self._auth_as(self.admin_user)
        res = self.client.get(reverse('users-list-create'))

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['count'], 3)
        self.assertEqual(len(res.data['results']), 3)
        expected_keys = {'id', 'email', 'role', 'employee_id', 'archived_at', 'must_change_password'}
        for item in res.data['results']:
            self.assertEqual(set(item.keys()), expected_keys)

    def test_create_user_returns_one_time_password_and_audits(self):
        """Create a user linked to an active employee with a working one-time password and audit row."""
        self._auth_as(self.admin_user)
        res = self.client.post(
            reverse('users-list-create'),
            {
                'email': '  NewMgr@Example.COM  ',
                'role': User.Role.SHIFT_MANAGER,
                'employee_id': str(self.employee.id),
            },
            format='json',
        )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        one_time_password = res.data['one_time_password']
        self.assertTrue(one_time_password)
        self.assertEqual(res.data['email'], 'newmgr@example.com')
        self.assertEqual(res.data['role'], User.Role.SHIFT_MANAGER)
        self.assertEqual(res.data['employee_id'], str(self.employee.id))
        self.assertTrue(res.data['must_change_password'])

        created = User.objects.get(pk=res.data['id'])
        self.assertTrue(created.must_change_password)

        # Returned password works for login; list endpoint never returns it
        cache.clear()
        self.assertEqual(self._login(created.email, one_time_password).status_code, status.HTTP_200_OK)
        list_res = self.client.get(reverse('users-list-create'))
        for item in list_res.data['results']:
            self.assertNotIn('one_time_password', item)
            self.assertNotIn('password', item)

        entry = Audit.objects.get(action='user.created', entity_id=created.id)
        self.assertEqual(entry.actor, self.admin_user)
        self.assertEqual(entry.entity_type, 'user')
        self._assert_no_secrets_in_audit(entry, one_time_password)

    def test_create_user_rejects_duplicate_email_and_invalid_employee(self):
        """Reject case-variant duplicate emails, deactivated employees, and already-linked employees."""
        self._auth_as(self.admin_user)

        dup = self.client.post(
            reverse('users-list-create'),
            {'email': 'HR@EXAMPLE.COM', 'role': User.Role.HR},
            format='json',
        )
        self.assertEqual(dup.status_code, status.HTTP_400_BAD_REQUEST)

        deact = self.client.post(
            reverse('users-list-create'),
            {
                'email': 'deact@example.com',
                'role': User.Role.SHIFT_MANAGER,
                'employee_id': str(self.deactivated_employee.id),
            },
            format='json',
        )
        self.assertEqual(deact.status_code, status.HTTP_400_BAD_REQUEST)

        self.hr_user.employee = self.employee
        self.hr_user.save(update_fields=['employee'])
        already_linked = self.client.post(
            reverse('users-list-create'),
            {
                'email': 'another@example.com',
                'role': User.Role.SHIFT_MANAGER,
                'employee_id': str(self.employee.id),
            },
            format='json',
        )
        self.assertEqual(already_linked.status_code, status.HTTP_400_BAD_REQUEST)

    def test_archive_revokes_tokens_blocks_access_and_audits(self):
        """Archive a user, revoke refresh tokens, block existing access tokens, and write an audit row."""
        target_tokens = self._auth_as(self.manager_user)
        self._auth_as(self.admin_user)

        res = self.client.post(reverse('users-archive', kwargs={'pk': self.manager_user.pk}))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertIsNotNone(res.data['archived_at'])

        self.manager_user.refresh_from_db()
        self.assertIsNotNone(self.manager_user.archived_at)
        self.assertEqual(BlacklistedToken.objects.filter(token__user=self.manager_user).count(), 1)

        # Existing access and refresh tokens stop working
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {target_tokens["access"]}')
        self.assertEqual(self.client.get(reverse('me')).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(
            self.client.post(reverse('auth-refresh'), {'refresh': target_tokens['refresh']}, format='json').status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        # Already archived -> 409
        self._auth_as(self.admin_user)
        again = self.client.post(reverse('users-archive', kwargs={'pk': self.manager_user.pk}))
        self.assertEqual(again.status_code, status.HTTP_409_CONFLICT)

        # Missing user -> 404
        missing = self.client.post(reverse('users-archive', kwargs={'pk': uuid.uuid4()}))
        self.assertEqual(missing.status_code, status.HTTP_404_NOT_FOUND)

        entry = Audit.objects.get(action='user.archived', entity_id=self.manager_user.id)
        self.assertEqual(entry.actor, self.admin_user)
        self._assert_no_secrets_in_audit(entry)

    def test_admin_cannot_archive_own_account(self):
        """Return 403 and leave the account active when an admin tries self-archive."""
        self._auth_as(self.admin_user)
        res = self.client.post(reverse('users-archive', kwargs={'pk': self.admin_user.pk}))

        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)
        self.admin_user.refresh_from_db()
        self.assertIsNone(self.admin_user.archived_at)
        self.assertFalse(Audit.objects.filter(action='user.archived', entity_id=self.admin_user.id).exists())

    def test_unarchive_restores_login_and_audits(self):
        """Unarchive an archived user, allow login again, and reject unarchiving active users."""
        self.manager_user.archived_at = timezone.now()
        self.manager_user.save(update_fields=['archived_at'])
        self._auth_as(self.admin_user)

        res = self.client.post(reverse('users-unarchive', kwargs={'pk': self.manager_user.pk}))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertIsNone(res.data['archived_at'])

        # Active user -> 409
        again = self.client.post(reverse('users-unarchive', kwargs={'pk': self.manager_user.pk}))
        self.assertEqual(again.status_code, status.HTTP_409_CONFLICT)

        cache.clear()
        self.assertEqual(self._login(self.manager_user.email, self.password).status_code, status.HTTP_200_OK)

        entry = Audit.objects.get(action='user.unarchived', entity_id=self.manager_user.id)
        self.assertEqual(entry.actor, self.admin_user)
        self._assert_no_secrets_in_audit(entry)

    def test_unarchive_user_with_deactivated_employee_returns_409(self):
        """Reject unarchiving a user whose linked employee is deactivated."""
        self.manager_user.employee = self.deactivated_employee
        self.manager_user.archived_at = timezone.now()
        self.manager_user.save(update_fields=['employee', 'archived_at'])
        self._auth_as(self.admin_user)

        res = self.client.post(reverse('users-unarchive', kwargs={'pk': self.manager_user.pk}))
        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)

        self.manager_user.refresh_from_db()
        self.assertIsNotNone(self.manager_user.archived_at)
        self.assertFalse(Audit.objects.filter(action='user.unarchived', entity_id=self.manager_user.id).exists())

    def test_reset_password_revokes_tokens_sets_flag_and_audits(self):
        """Reset password to a one-time value, revoke old tokens, set flag, and reject archived users."""
        target_tokens = self._auth_as(self.hr_user)
        self._auth_as(self.admin_user)

        res = self.client.post(reverse('users-reset-password', kwargs={'pk': self.hr_user.pk}))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        one_time_password = res.data['one_time_password']
        self.assertTrue(one_time_password)
        self.assertTrue(res.data['must_change_password'])

        self.hr_user.refresh_from_db()
        self.assertTrue(self.hr_user.must_change_password)
        self.assertEqual(BlacklistedToken.objects.filter(token__user=self.hr_user).count(), 1)

        # Old access and refresh tokens stop working
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {target_tokens["access"]}')
        self.assertEqual(self.client.get(reverse('me')).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(
            self.client.post(reverse('auth-refresh'), {'refresh': target_tokens['refresh']}, format='json').status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        # Old password fails; new one-time password works
        cache.clear()
        self.assertEqual(self._login(self.hr_user.email, self.password).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self._login(self.hr_user.email, one_time_password).status_code, status.HTTP_200_OK)

        entry = Audit.objects.get(action='user.password_reset', entity_id=self.hr_user.id)
        self.assertEqual(entry.actor, self.admin_user)
        self._assert_no_secrets_in_audit(entry, one_time_password)

        # Archived user cannot have password reset -> 409
        self.hr_user.archived_at = timezone.now()
        self.hr_user.save(update_fields=['archived_at'])
        self._auth_as(self.admin_user)
        archived_res = self.client.post(reverse('users-reset-password', kwargs={'pk': self.hr_user.pk}))
        self.assertEqual(archived_res.status_code, status.HTTP_409_CONFLICT)


class UserUnarchiveDeactivateConcurrencyTests(TransactionTestCase):
    """Verify employee -> user locking prevents unarchiving a user during employee deactivation."""

    def test_concurrent_unarchive_versus_deactivate_keeps_user_archived(self):
        """Race unarchive and employee deactivate; a deactivated employee's user must end archived."""
        dept = Department.objects.create(name='Ops')
        admin_user = User.objects.create_user(
            email='unarch-race-admin@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SYSTEM_ADMIN,
            must_change_password=False,
        )
        hr_user = User.objects.create_user(
            email='unarch-race-hr@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.HR,
            must_change_password=False,
        )
        employee = Employee.objects.create(
            name='Mina',
            last_name='Alemu',
            department=dept,
        )
        target_user = User.objects.create_user(
            email='unarch-race-target@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SHIFT_MANAGER,
            employee=employee,
            archived_at=timezone.now(),
            must_change_password=False,
        )

        unarchive_url = reverse('users-unarchive', kwargs={'pk': target_user.pk})
        deactivate_url = reverse('employees-deactivate', kwargs={'pk': employee.pk})

        barrier = threading.Barrier(2)
        outcomes: dict[str, int] = {}
        outcomes_lock = threading.Lock()

        def run_unarchive():
            """Call user unarchive concurrently after waiting at the barrier."""
            close_old_connections()
            client = APIClient()
            client.force_authenticate(user=admin_user)
            try:
                barrier.wait(timeout=5)
                res = client.post(unarchive_url)
                with outcomes_lock:
                    outcomes['unarchive'] = res.status_code
            finally:
                connection.close()

        def run_deactivate():
            """Call employee deactivate concurrently after waiting at the barrier."""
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

        t1 = threading.Thread(target=run_unarchive)
        t2 = threading.Thread(target=run_deactivate)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertIn(
            (outcomes['unarchive'], outcomes['deactivate']),
            (
                (status.HTTP_200_OK, status.HTTP_200_OK),
                (status.HTTP_409_CONFLICT, status.HTTP_200_OK),
            ),
        )
        employee.refresh_from_db()
        target_user.refresh_from_db()
        self.assertIsNotNone(employee.deactivated_at)
        self.assertIsNotNone(target_user.archived_at)
