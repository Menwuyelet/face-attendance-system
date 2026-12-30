"""API and authentication tests for capture devices and user/device auth isolation."""

import uuid

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, APITestCase
from rest_framework.views import APIView

from accounts.models import Department
from audit.models import Audit
from devices.authentication import DeviceAuthentication
from devices.models import Device, hash_device_key
from devices.permissions import IsAuthenticatedDevice

User = get_user_model()

TEST_CACHE_SETTINGS = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'devices-test-cache',
    }
}


class _DeviceOnlyProbeView(APIView):
    """Test-only view mirroring POST /scans/ auth and permission setup."""

    authentication_classes = [DeviceAuthentication]
    permission_classes = [IsAuthenticatedDevice]

    def get(self, request):
        """Echo device ID and confirm request.user is not authenticated."""
        return Response(
            {
                'device_id': str(request.auth.id),
                'user_authenticated': request.user.is_authenticated,
            },
            status=status.HTTP_200_OK,
        )


@override_settings(CACHES=TEST_CACHE_SETTINGS)
class DeviceAPITests(APITestCase):
    """Verify admin-only device CRUD, one-time key secrecy, and auth separation."""

    def setUp(self):
        """Seed roles and two departments."""
        cache.clear()
        self.password = 'Str0ng!Passphrase#2026'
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
        self.mgr_user = User.objects.create_user(
            email='mgr@example.com',
            password=self.password,
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
        )

    def _login_bearer(self, user) -> str:
        """Log in as user and return their JWT access token."""
        cache.clear()
        res = self.client.post(
            reverse('auth-login'),
            {'email': user.email, 'password': self.password},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        return res.data['access']

    def test_device_endpoints_are_system_admin_only(self):
        """Deny hr and shift_manager (403) on list, create, and revoke."""
        list_url = reverse('devices-list-create')
        device = Device.objects.create(
            department=self.ops,
            name='Gate 1',
            key_hash=hash_device_key('sample-raw-key'),
        )
        revoke_url = reverse('devices-revoke', kwargs={'pk': device.pk})

        for actor in (self.hr_user, self.mgr_user):
            self.client.force_authenticate(user=actor)
            self.assertEqual(self.client.get(list_url).status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(
                self.client.post(list_url, {'name': 'X', 'department_id': str(self.ops.id)}, format='json').status_code,
                status.HTTP_403_FORBIDDEN,
            )
            self.assertEqual(self.client.post(revoke_url).status_code, status.HTTP_403_FORBIDDEN)

    def test_register_list_filters_duplicate_revoke_and_key_secrecy(self):
        """Return key once, store SHA-256 hash only, never audit key/hash, and enforce 409 rules."""
        self.client.force_authenticate(user=self.admin_user)
        list_url = reverse('devices-list-create')

        # Strict UUID validation on department_id.
        for bad_dept in (None, 123, [str(self.ops.id)], 'not-a-uuid'):
            with self.subTest(bad_dept=bad_dept):
                res = self.client.post(list_url, {'name': 'Bad', 'department_id': bad_dept}, format='json')
                self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Register device -> plaintext key returned once; DB stores SHA-256 hash.
        res = self.client.post(
            list_url,
            {'name': '  Main Entrance  ', 'department_id': str(self.ops.id)},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        raw_key = res.data['key']
        device_id = uuid.UUID(res.data['id'])
        self.assertEqual(res.data['name'], 'Main Entrance')
        self.assertEqual(
            set(res.data.keys()),
            {'id', 'name', 'department_id', 'department_name', 'active', 'revoked_at', 'key'},
        )

        device = Device.objects.get(pk=device_id)
        self.assertEqual(device.key_hash, hash_device_key(raw_key))
        self.assertNotEqual(device.key_hash, raw_key)

        # Duplicate CI name in same department -> 409; allowed in another department -> 201.
        self.assertEqual(
            self.client.post(
                list_url,
                {'name': 'main entrance', 'department_id': str(self.ops.id)},
                format='json',
            ).status_code,
            status.HTTP_409_CONFLICT,
        )
        res_other = self.client.post(
            list_url,
            {'name': 'main entrance', 'department_id': str(self.security.id)},
            format='json',
        )
        self.assertEqual(res_other.status_code, status.HTTP_201_CREATED)

        # List omits key and key_hash; supports pagination and filters.
        listed = self.client.get(f'{list_url}?department={self.ops.id}&active=true')
        self.assertEqual(listed.status_code, status.HTTP_200_OK)
        self.assertEqual(listed.data['count'], 1)
        row = listed.data['results'][0]
        self.assertEqual(
            set(row.keys()),
            {'id', 'name', 'department_id', 'department_name', 'active', 'revoked_at'},
        )
        self.assertNotIn('key', row)
        self.assertNotIn('key_hash', row)

        # Revoke -> active=False, revoked_at set, key omitted; second revoke -> 409.
        revoke_url = reverse('devices-revoke', kwargs={'pk': device_id})
        revoked = self.client.post(revoke_url)
        self.assertEqual(revoked.status_code, status.HTTP_200_OK)
        self.assertFalse(revoked.data['active'])
        self.assertIsNotNone(revoked.data['revoked_at'])
        self.assertNotIn('key', revoked.data)
        self.assertEqual(self.client.post(revoke_url).status_code, status.HTTP_409_CONFLICT)

        # Active=false filter returns only the revoked device.
        inactive_list = self.client.get(f'{list_url}?active=false')
        self.assertEqual([item['id'] for item in inactive_list.data['results']], [str(device_id)])

        # Audit entries never contain plaintext key or key_hash.
        audits = list(Audit.objects.filter(entity_type='device', entity_id=device_id))
        self.assertEqual({a.action for a in audits}, {'device.created', 'device.revoked'})
        for audit in audits:
            serialized = f'{audit.old_value} {audit.new_value} {audit.reason}'
            self.assertNotIn(raw_key, serialized)
            self.assertNotIn(device.key_hash, serialized)

    def test_device_authentication_and_user_isolation(self):
        """Accept valid Device key on device-only view, reject bad/revoked/Bearer with 401, and block Device key on user routes."""
        self.client.force_authenticate(user=self.admin_user)
        reg = self.client.post(
            reverse('devices-list-create'),
            {'name': 'Door A', 'department_id': str(self.ops.id)},
            format='json',
        )
        raw_key = reg.data['key']
        device_id = reg.data['id']

        admin_jwt = self._login_bearer(self.admin_user)
        factory = APIRequestFactory()
        probe = _DeviceOnlyProbeView.as_view()

        # Valid Device key succeeds; device is in request.auth, request.user is AnonymousUser.
        req_ok = factory.get('/probe/', HTTP_AUTHORIZATION=f'Device {raw_key}')
        res_ok = probe(req_ok)
        self.assertEqual(res_ok.status_code, status.HTTP_200_OK)
        self.assertEqual(res_ok.data['device_id'], device_id)
        self.assertFalse(res_ok.data['user_authenticated'])

        # Missing header, empty key, unknown key, or user Bearer token -> 401 on device-only view.
        for header in ('', 'Device ', 'Device unknown-key', f'Bearer {admin_jwt}'):
            with self.subTest(header=header):
                kwargs = {'HTTP_AUTHORIZATION': header} if header else {}
                res = probe(factory.get('/probe/', **kwargs))
                self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)

        # Device key cannot access user endpoints (401).
        self.client.force_authenticate(user=None)
        self.client.credentials(HTTP_AUTHORIZATION=f'Device {raw_key}')
        self.assertEqual(self.client.get(reverse('me')).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self.client.get(reverse('devices-list-create')).status_code, status.HTTP_401_UNAUTHORIZED)

        # Revoked device key gets 401 on device-only view.
        self.client.credentials()
        self.client.force_authenticate(user=self.admin_user)
        self.assertEqual(
            self.client.post(reverse('devices-revoke', kwargs={'pk': device_id})).status_code,
            status.HTTP_200_OK,
        )
        res_revoked = probe(factory.get('/probe/', HTTP_AUTHORIZATION=f'Device {raw_key}'))
        self.assertEqual(res_revoked.status_code, status.HTTP_401_UNAUTHORIZED)
