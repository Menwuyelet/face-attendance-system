"""Guard tests ensuring API endpoints enforce the password-change requirement."""

from django.test import SimpleTestCase
from django.urls import URLPattern, get_resolver

from accounts.permissions import PasswordChangeNotRequired

OPEN_ROUTES = {'auth-login', 'auth-refresh', 'auth-logout', 'auth-change-password'}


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
    """Verify non-exempt API views include PasswordChangeNotRequired."""

    def test_every_api_view_enforces_password_change(self):
        """Assert each protected API route includes PasswordChangeNotRequired."""
        for p in api_routes(get_resolver().url_patterns):
            if p.name in OPEN_ROUTES:
                continue
            with self.subTest(route=p.name):
                self.assertIn(PasswordChangeNotRequired, p.callback.view_class.permission_classes)
