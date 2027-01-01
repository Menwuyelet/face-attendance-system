"""Guard tests ensuring API endpoints enforce the password-change requirement."""

from types import SimpleNamespace

from django.contrib.auth.models import AnonymousUser
from django.test import SimpleTestCase, TestCase
from django.urls import URLPattern, get_resolver
from rest_framework.test import APIRequestFactory

from accounts.models import User
from accounts.permissions import IsHR, IsSystemAdmin, PasswordChangeNotRequired
from devices.permissions import IsAuthenticatedDevice

OPEN_ROUTES = {'auth-login', 'auth-refresh', 'auth-logout', 'auth-change-password'}
# Device-only endpoints use DeviceAuthentication + IsAuthenticatedDevice instead of user auth.
DEVICE_ROUTES: set[str] = {'scans-submit'}


def api_routes(patterns, prefix=''):
    """Yield every URLPattern whose resolved route starts with 'api/'."""
    for p in patterns:
        route = prefix + str(p.pattern)
        if isinstance(p, URLPattern):
            if route.startswith('api/'):
                yield p
        else:
            yield from api_routes(p.url_patterns, route)


class PasswordBlockCoverageTest(SimpleTestCase):
    """Verify non-exempt API view methods enforce PasswordChangeNotRequired or IsAuthenticatedDevice."""

    def test_every_api_view_enforces_password_change(self):
        """Assert protected user views require PasswordChangeNotRequired and device views require IsAuthenticatedDevice."""
        for p in api_routes(get_resolver().url_patterns):
            if p.name in OPEN_ROUTES:
                continue
            view_class = p.callback.view_class
            for method in view_class.http_method_names:
                if method == 'options' or not hasattr(view_class, method):
                    continue
                with self.subTest(route=p.name, method=method.upper()):
                    view = view_class()
                    view.request = SimpleNamespace(method=method.upper())
                    perms = view.get_permissions()
                    if p.name in DEVICE_ROUTES:
                        self.assertTrue(
                            any(isinstance(perm, IsAuthenticatedDevice) for perm in perms),
                            f'{p.name} ({method.upper()}) is missing IsAuthenticatedDevice',
                        )
                    else:
                        self.assertTrue(
                            any(isinstance(perm, PasswordChangeNotRequired) for perm in perms),
                            f'{p.name} ({method.upper()}) is missing PasswordChangeNotRequired',
                        )


class RolePermissionsTest(TestCase):
    """Verify IsSystemAdmin and IsHR enforce exact role-based access."""

    def setUp(self):
        """Create users for each role and a request factory."""
        self.factory = APIRequestFactory()
        password = 'Str0ng!Passphrase#2026'
        self.admin_user = User.objects.create_user(
            email='admin@example.com',
            password=password,
            role=User.Role.SYSTEM_ADMIN,
        )
        self.hr_user = User.objects.create_user(
            email='hr@example.com',
            password=password,
            role=User.Role.HR,
        )
        self.manager_user = User.objects.create_user(
            email='manager@example.com',
            password=password,
            role=User.Role.SHIFT_MANAGER,
        )

    def _request_as(self, user):
        """Build a GET request attributed to the given user."""
        request = self.factory.get('/')
        request.user = user
        return request

    def test_is_system_admin_allows_only_system_admin(self):
        """Allow system_admin and deny hr, shift_manager, and anonymous users."""
        permission = IsSystemAdmin()
        self.assertTrue(permission.has_permission(self._request_as(self.admin_user), None))
        self.assertFalse(permission.has_permission(self._request_as(self.hr_user), None))
        self.assertFalse(permission.has_permission(self._request_as(self.manager_user), None))
        self.assertFalse(permission.has_permission(self._request_as(AnonymousUser()), None))

    def test_is_system_admin_denies_superuser_with_other_role(self):
        """Ensure is_staff and is_superuser do not bypass the system_admin role check."""
        hr_superuser = User.objects.create_superuser(
            email='hr-super@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.HR,
        )
        self.assertFalse(IsSystemAdmin().has_permission(self._request_as(hr_superuser), None))

    def test_is_hr_allows_only_hr(self):
        """Allow hr and deny system_admin, shift_manager, and anonymous users."""
        permission = IsHR()
        self.assertTrue(permission.has_permission(self._request_as(self.hr_user), None))
        self.assertFalse(permission.has_permission(self._request_as(self.admin_user), None))
        self.assertFalse(permission.has_permission(self._request_as(self.manager_user), None))
        self.assertFalse(permission.has_permission(self._request_as(AnonymousUser()), None))

    def test_is_hr_denies_superuser_with_other_role(self):
        """Ensure is_staff and is_superuser do not bypass the hr role check."""
        admin_superuser = User.objects.create_superuser(
            email='admin-super@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SYSTEM_ADMIN,
        )
        self.assertFalse(IsHR().has_permission(self._request_as(admin_superuser), None))
