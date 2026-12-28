from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

from accounts.models import Department, Employee

User = get_user_model()

TEST_CACHE_SETTINGS = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'auth-test-cache',
    }
}


@override_settings(CACHES=TEST_CACHE_SETTINGS)
class AuthFlowTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.password = 'Str0ng!Passphrase#2026'
        self.new_password = 'An0ther!Strong#Pass2027'
        self.department = Department.objects.create(name='Operations')
        self.employee = Employee.objects.create(
            name='Abebe',
            last_name='Kebede',
            department=self.department,
        )
        self.user = User.objects.create_user(
            email='manager@example.com',
            password=self.password,
            role=User.Role.SHIFT_MANAGER,
            employee=self.employee,
        )
        self.other_user = User.objects.create_user(
            email='hr@example.com',
            password=self.password,
            role=User.Role.HR,
        )

    def _login(self, email: str, password: str):
        return self.client.post(
            reverse('auth-login'),
            {'email': email, 'password': password},
            format='json',
        )

    def _auth(self, access_token: str):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {access_token}')

    def test_login_success_normalizes_email_and_includes_employee_id(self):
        response = self._login('  MaNaGeR@Example.COM  ', self.password)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn('access', response.data)
        self.assertIn('refresh', response.data)
        self.assertEqual(
            response.data['user'],
            {
                'id': str(self.user.id),
                'email': 'manager@example.com',
                'role': User.Role.SHIFT_MANAGER,
                'must_change_password': True,
                'employee_id': str(self.employee.id),
            },
        )

    def test_login_without_linked_employee_omits_employee_id(self):
        response = self._login(self.other_user.email, self.password)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn('employee_id', response.data['user'])

    def test_login_invalid_credentials_returns_401(self):
        response = self._login(self.user.email, 'wrong-password')

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_archived_user_cannot_login_refresh_or_access_me(self):
        login_res = self._login(self.user.email, self.password)
        self.assertEqual(login_res.status_code, status.HTTP_200_OK)
        access = login_res.data['access']
        refresh = login_res.data['refresh']

        self.user.archived_at = timezone.now()
        self.user.save(update_fields=['archived_at'])

        # Cannot log in again
        self.assertEqual(self._login(self.user.email, self.password).status_code, status.HTTP_401_UNAUTHORIZED)

        # Cannot refresh even before the refresh token is explicitly blacklisted
        refresh_res = self.client.post(reverse('auth-refresh'), {'refresh': refresh}, format='json')
        self.assertEqual(refresh_res.status_code, status.HTTP_401_UNAUTHORIZED)

        # Existing access token rejected on /me/
        self._auth(access)
        self.assertEqual(self.client.get(reverse('me')).status_code, status.HTTP_401_UNAUTHORIZED)

    def test_refresh_rotates_and_blacklists_previous_token(self):
        login_res = self._login(self.user.email, self.password)
        old_refresh = login_res.data['refresh']

        refresh_res = self.client.post(reverse('auth-refresh'), {'refresh': old_refresh}, format='json')
        self.assertEqual(refresh_res.status_code, status.HTTP_200_OK)
        self.assertIn('access', refresh_res.data)
        self.assertIn('refresh', refresh_res.data)
        self.assertNotEqual(refresh_res.data['refresh'], old_refresh)

        # Old rotated token must be rejected
        reuse_res = self.client.post(reverse('auth-refresh'), {'refresh': old_refresh}, format='json')
        self.assertEqual(reuse_res.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_refresh_invalid_token_returns_401(self):
        response = self.client.post(reverse('auth-refresh'), {'refresh': 'not-a-jwt'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_logout_blacklists_refresh_token(self):
        login_res = self._login(self.user.email, self.password)
        self._auth(login_res.data['access'])
        refresh = login_res.data['refresh']

        logout_res = self.client.post(reverse('auth-logout'), {'refresh': refresh}, format='json')
        self.assertEqual(logout_res.status_code, status.HTTP_200_OK)

        # Token cannot be refreshed or logged out a second time
        self.assertEqual(
            self.client.post(reverse('auth-refresh'), {'refresh': refresh}, format='json').status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.assertEqual(
            self.client.post(reverse('auth-logout'), {'refresh': refresh}, format='json').status_code,
            status.HTTP_400_BAD_REQUEST,
        )

    def test_logout_other_users_token_returns_403(self):
        user_login = self._login(self.user.email, self.password)
        other_login = self._login(self.other_user.email, self.password)

        self._auth(user_login.data['access'])
        response = self.client.post(
            reverse('auth-logout'),
            {'refresh': other_login.data['refresh']},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_logout_requires_authentication(self):
        response = self.client.post(reverse('auth-logout'), {'refresh': 'anything'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_change_password_clears_flag_blacklists_previous_tokens_and_issues_new_pair(self):
        first_login = self._login(self.user.email, self.password)
        second_login = self._login(self.user.email, self.password)
        old_access_1 = first_login.data['access']
        old_access_2 = second_login.data['access']
        old_refresh_1 = first_login.data['refresh']
        old_refresh_2 = second_login.data['refresh']

        self._auth(old_access_2)
        res = self.client.post(
            reverse('auth-change-password'),
            {'old_password': self.password, 'new_password': self.new_password},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertIn('access', res.data)
        self.assertIn('refresh', res.data)

        self.user.refresh_from_db()
        self.assertFalse(self.user.must_change_password)

        # Previous access tokens are revoked via CHECK_REVOKE_TOKEN
        self._auth(old_access_1)
        self.assertEqual(self.client.get(reverse('me')).status_code, status.HTTP_401_UNAUTHORIZED)
        self._auth(old_access_2)
        self.assertEqual(self.client.get(reverse('me')).status_code, status.HTTP_401_UNAUTHORIZED)

        # Previous refresh tokens are blacklisted
        self.assertEqual(
            self.client.post(reverse('auth-refresh'), {'refresh': old_refresh_1}, format='json').status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.assertEqual(
            self.client.post(reverse('auth-refresh'), {'refresh': old_refresh_2}, format='json').status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.assertEqual(BlacklistedToken.objects.filter(token__user=self.user).count(), 2)
        self.assertEqual(OutstandingToken.objects.filter(user=self.user).count(), 3)

        # New access and refresh tokens work
        self._auth(res.data['access'])
        self.assertEqual(self.client.get(reverse('me')).status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.client.post(reverse('auth-refresh'), {'refresh': res.data['refresh']}, format='json').status_code,
            status.HTTP_200_OK,
        )

        # Old password rejected; new password accepted
        self.assertEqual(self._login(self.user.email, self.password).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self._login(self.user.email, self.new_password).status_code, status.HTTP_200_OK)

    def test_change_password_rejects_wrong_old_password(self):
        login_res = self._login(self.user.email, self.password)
        self._auth(login_res.data['access'])

        res = self.client.post(
            reverse('auth-change-password'),
            {'old_password': 'wrong', 'new_password': self.new_password},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('old_password', res.data)

    def test_change_password_rejects_reusing_old_password(self):
        login_res = self._login(self.user.email, self.password)
        self._auth(login_res.data['access'])

        res = self.client.post(
            reverse('auth-change-password'),
            {'old_password': self.password, 'new_password': self.password},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('new_password', res.data)

    def test_change_password_rejects_weak_password(self):
        login_res = self._login(self.user.email, self.password)
        self._auth(login_res.data['access'])

        res = self.client.post(
            reverse('auth-change-password'),
            {'old_password': self.password, 'new_password': '123'},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('new_password', res.data)

    def test_me_returns_profile_with_and_without_employee(self):
        self.assertEqual(self.client.get(reverse('me')).status_code, status.HTTP_401_UNAUTHORIZED)

        self.user.must_change_password = False
        self.user.save(update_fields=['must_change_password'])
        self.other_user.must_change_password = False
        self.other_user.save(update_fields=['must_change_password'])

        login_res = self._login(self.user.email, self.password)
        self._auth(login_res.data['access'])
        me_res = self.client.get(reverse('me'))
        self.assertEqual(me_res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            me_res.data,
            {
                'id': str(self.user.id),
                'email': self.user.email,
                'role': User.Role.SHIFT_MANAGER,
                'must_change_password': False,
                'employee': {
                    'id': str(self.employee.id),
                    'name': 'Abebe',
                    'last_name': 'Kebede',
                    'department_id': str(self.department.id),
                    'department_name': 'Operations',
                },
            },
        )

        other_login = self._login(self.other_user.email, self.password)
        self._auth(other_login.data['access'])
        other_me = self.client.get(reverse('me'))
        self.assertEqual(other_me.status_code, status.HTTP_200_OK)
        self.assertIsNone(other_me.data['employee'])

    def test_flagged_user_gets_403_on_me_and_can_still_change_password(self):
        login_res = self._login(self.user.email, self.password)
        self._auth(login_res.data['access'])

        self.assertEqual(self.client.get(reverse('me')).status_code, status.HTTP_403_FORBIDDEN)

        change_res = self.client.post(
            reverse('auth-change-password'),
            {'old_password': self.password, 'new_password': self.new_password},
            format='json',
        )
        self.assertEqual(change_res.status_code, status.HTTP_200_OK)

    def test_flagged_user_gets_200_on_me_after_changing_password(self):
        login_res = self._login(self.user.email, self.password)
        self._auth(login_res.data['access'])

        self.assertEqual(self.client.get(reverse('me')).status_code, status.HTTP_403_FORBIDDEN)

        change_res = self.client.post(
            reverse('auth-change-password'),
            {'old_password': self.password, 'new_password': self.new_password},
            format='json',
        )
        self.assertEqual(change_res.status_code, status.HTTP_200_OK)

        self._auth(change_res.data['access'])
        me_res = self.client.get(reverse('me'))
        self.assertEqual(me_res.status_code, status.HTTP_200_OK)
        self.assertFalse(me_res.data['must_change_password'])

    def test_login_rate_limit_returns_429(self):
        # Default LOGIN_RATE_LIMIT is 5/minute; 6th request should be throttled.
        for _ in range(5):
            res = self._login(self.user.email, 'wrong-password')
            self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)

        throttled_res = self._login(self.user.email, 'wrong-password')
        self.assertEqual(throttled_res.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_login_rate_limit_ignores_spoofed_forwarded_for(self):
        # With NUM_PROXIES=0, rotating X-Forwarded-For must not reset throttle identity.
        for i in range(5):
            res = self.client.post(
                reverse('auth-login'),
                {'email': self.user.email, 'password': 'wrong-password'},
                format='json',
                HTTP_X_FORWARDED_FOR=f'203.0.113.{i + 1}',
            )
            self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)

        throttled_res = self.client.post(
            reverse('auth-login'),
            {'email': self.user.email, 'password': 'wrong-password'},
            format='json',
            HTTP_X_FORWARDED_FOR='203.0.113.99',
        )
        self.assertEqual(throttled_res.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
