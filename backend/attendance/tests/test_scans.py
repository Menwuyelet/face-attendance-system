"""Tests for device-only POST /api/v1/scans/ matching, rules, throttling, and concurrency."""

import threading
from datetime import datetime, time, timedelta, timezone as dt_timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import cv2
import numpy as np
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import close_old_connections, connection
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from accounts.models import Department, Employee
from attendance.models import AttendanceEvent, Record, Session
from audit.models import Audit
from biometrics import services as bio_services
from biometrics.models import Biometrics
from devices.models import Device, generate_device_key, hash_device_key
from leaves.models import Leave
from shifts.models import Shift, ShiftAssignment

User = get_user_model()

TEST_BIOMETRIC_KEY = 'Y2ktb25seS10ZXN0LWJpb21ldHJpYy1rZXktMzItYnk='
TEST_CACHE_SETTINGS = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'scans-test-cache',
    }
}


def _make_real_png_bytes() -> bytes:
    """Encode a small valid in-memory PNG image via OpenCV."""
    img = np.zeros((100, 100, 3), dtype=np.uint8)
    ok, buf = cv2.imencode('.png', img)
    assert ok
    return buf.tobytes()


def _unit_vec(axis: int) -> np.ndarray:
    """Return a 512-d float32 unit vector pointing along axis."""
    vec = np.zeros(512, dtype=np.float32)
    vec[axis] = 1.0
    return vec


class _FakeScanService:
    """Fake FaceRecognitionService using real Fernet + cosine math with zero model downloads."""

    def __init__(self, *, probe_embedding=None, face_count=1, real_service=None):
        """Store probe output and delegate crypto/match to real_service (or fallback helpers)."""
        self.probe_embedding = probe_embedding
        self.face_count = face_count
        self.real_service = real_service
        self.seen_in_atomic: list[bool] = []

    def extract_embedding_with_count(self, image_bytes: bytes):
        """Track transaction state and return configured (probe_embedding, face_count)."""
        self.seen_in_atomic.append(connection.in_atomic_block)
        return self.probe_embedding, self.face_count

    def decrypt_embedding(self, ciphertext: bytes):
        """Decrypt using the real Fernet service."""
        return self.real_service.decrypt_embedding(ciphertext)

    def match(self, emb_a, emb_b, threshold=None):
        """Compute cosine similarity using the real EmbeddingMatcher."""
        return self.real_service.match(emb_a, emb_b, threshold=threshold)


@override_settings(
    CACHES=TEST_CACHE_SETTINGS,
    BIOMETRIC_SECRET_KEY=TEST_BIOMETRIC_KEY,
    FACE_MATCH_THRESHOLD=0.6,
    FACE_MATCH_MIN_GAP=0.1,
    ORG_TIME_ZONE='Africa/Addis_Ababa',
    REST_FRAMEWORK={
        'DEFAULT_AUTHENTICATION_CLASSES': ('rest_framework_simplejwt.authentication.JWTAuthentication',),
        'DEFAULT_PERMISSION_CLASSES': (
            'rest_framework.permissions.IsAuthenticated',
            'accounts.permissions.PasswordChangeNotRequired',
        ),
        'DEFAULT_THROTTLE_RATES': {'login': '5/minute', 'scan': '120/minute'},
        'NUM_PROXIES': 0,
    },
)
class ScanAPITests(APITestCase):
    """Verify device auth, matching threshold/gap, scan attendance rules, and rate limits."""

    def setUp(self):
        """Seed departments, device, manager, shifts, employees, biometrics, and sessions."""
        cache.clear()
        bio_services.reset_face_service()
        self.real_service = bio_services.get_face_service()
        self.png_bytes = _make_real_png_bytes()
        self.url = reverse('scans-submit')

        self.dept = Department.objects.create(name='Operations')
        self.other_dept = Department.objects.create(name='Security')

        self.raw_device_key = generate_device_key()
        self.device = Device.objects.create(
            department=self.dept,
            name='Gate A',
            key_hash=hash_device_key(self.raw_device_key),
            active=True,
        )
        self.revoked_raw_key = generate_device_key()
        Device.objects.create(
            department=self.dept,
            name='Gate Old',
            key_hash=hash_device_key(self.revoked_raw_key),
            active=False,
            revoked_at=timezone.now(),
        )

        self.manager = User.objects.create_user(
            email='scan-mgr@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
        )
        self.shift = Shift.objects.create(
            name='Morning',
            department=self.dept,
            manager=self.manager,
            start_time=time(8, 0),
            end_time=time(16, 0),
            working_days=[1, 2, 3, 4, 5, 6, 7],
            grace_period=10,
            check_in_opens_before=15,
            check_out_opens_after=0,
            session_duration=30,
        )

        tz = ZoneInfo('Africa/Addis_Ababa')
        self.shift_date = datetime(2027, 1, 4, 8, 0, tzinfo=tz).date()
        self.in_open_utc = datetime(2027, 1, 4, 7, 45, tzinfo=tz).astimezone(dt_timezone.utc)
        self.in_close_utc = datetime(2027, 1, 4, 8, 15, tzinfo=tz).astimezone(dt_timezone.utc)
        self.out_open_utc = datetime(2027, 1, 4, 16, 0, tzinfo=tz).astimezone(dt_timezone.utc)
        self.out_close_utc = datetime(2027, 1, 4, 16, 30, tzinfo=tz).astimezone(dt_timezone.utc)

        self.emp1 = Employee.objects.create(name='Abebe', last_name='Kebede', department=self.dept)
        self.emp2 = Employee.objects.create(name='Hana', last_name='Bekele', department=self.dept)
        self.other_emp = Employee.objects.create(name='Dawit', last_name='Tadesse', department=self.other_dept)

        ShiftAssignment.objects.create(employee=self.emp1, shift=self.shift, start_date=self.shift_date)
        ShiftAssignment.objects.create(employee=self.emp2, shift=self.shift, start_date=self.shift_date)

        self.emb1 = _unit_vec(0)
        self.emb2 = _unit_vec(1)
        self.bio1 = Biometrics.objects.create(
            employee=self.emp1,
            encrypted_data=self.real_service.encrypt_embedding(self.emb1),
        )
        self.bio2 = Biometrics.objects.create(
            employee=self.emp2,
            encrypted_data=self.real_service.encrypt_embedding(self.emb2),
        )

        self.in_session = Session.objects.create(
            shift=self.shift,
            date=self.shift_date,
            type=Session.Type.IN,
            opening_time=self.in_open_utc,
            close_time=self.in_close_utc,
            opened_at=self.in_open_utc,
            status=Session.Status.OPEN,
        )

    def _upload(self, content: bytes | None = None, name: str = 'face.png'):
        """Create an in-memory multipart image upload."""
        return SimpleUploadedFile(name, self.png_bytes if content is None else content, content_type='image/png')

    def _auth_device(self, key: str | None = None):
        """Set Authorization: Device <key> header."""
        self.client.credentials(HTTP_AUTHORIZATION=f'Device {self.raw_device_key if key is None else key}')

    def _post_scan(self, fake_service: _FakeScanService, *, now=None, content=None):
        """Submit POST /api/v1/scans/ with a mocked face service and optional frozen clock."""
        target_now = now or datetime(2027, 1, 4, 7, 52, tzinfo=ZoneInfo('Africa/Addis_Ababa')).astimezone(dt_timezone.utc)
        with patch('attendance.views.get_face_service', return_value=fake_service):
            with patch('attendance.views.timezone.now', return_value=target_now):
                return self.client.post(self.url, {'image': self._upload(content)}, format='multipart')

    def test_device_auth_and_isolation(self):
        """Reject missing/bad/revoked keys and user JWTs (401); block device keys on user routes."""
        self.client.credentials()
        self.assertEqual(self.client.post(self.url).status_code, status.HTTP_401_UNAUTHORIZED)

        self._auth_device('wrong-key')
        self.assertEqual(self.client.post(self.url).status_code, status.HTTP_401_UNAUTHORIZED)

        self._auth_device(self.revoked_raw_key)
        self.assertEqual(self.client.post(self.url).status_code, status.HTTP_401_UNAUTHORIZED)

        # User JWT cannot authenticate on device-only scan endpoint.
        cache.clear()
        login_res = self.client.post(
            reverse('auth-login'),
            {'email': self.manager.email, 'password': 'Str0ng!Passphrase#2026'},
            format='json',
        )
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {login_res.data["access"]}')
        self.assertEqual(self.client.post(self.url).status_code, status.HTTP_401_UNAUTHORIZED)

        # Device key cannot access human user endpoint.
        self._auth_device()
        self.assertEqual(self.client.get(reverse('me')).status_code, status.HTTP_401_UNAUTHORIZED)

    def test_no_open_session_and_image_errors(self):
        """Return 409 when no session is open and 400/413/422/503 on bad input or config."""
        self._auth_device()
        self.in_session.status = Session.Status.SCHEDULED
        self.in_session.save(update_fields=['status'])

        res = self._post_scan(_FakeScanService(probe_embedding=self.emb1))
        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(res.data['detail'], 'no_open_session')

        self.in_session.status = Session.Status.OPEN
        self.in_session.save(update_fields=['status'])

        self.assertEqual(self.client.post(self.url, {}, format='multipart').status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self._post_scan(_FakeScanService(probe_embedding=self.emb1), content=b'x' * (bio_services.MAX_IMAGE_BYTES + 1)).status_code,
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        )
        self.assertEqual(
            self._post_scan(_FakeScanService(probe_embedding=self.emb1), content=b'not-an-image').status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        no_face = self._post_scan(_FakeScanService(probe_embedding=None, face_count=0))
        self.assertEqual(no_face.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
        self.assertEqual(no_face.data['detail'], 'no_face')

        multi_face = self._post_scan(_FakeScanService(probe_embedding=self.emb1, face_count=2))
        self.assertEqual(multi_face.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
        self.assertEqual(multi_face.data['detail'], 'multiple_faces')

        with override_settings(BIOMETRIC_SECRET_KEY=''):
            bio_services.reset_face_service()
            res = self.client.post(self.url, {'image': self._upload()}, format='multipart')
            self.assertEqual(res.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)

    def test_matching_threshold_gap_scoping_and_corrupt_candidate_skip(self):
        """Enforce threshold, second-best score gap, department scoping, deactivation, and corrupt-row skip."""
        self._auth_device()

        # Below threshold (cosine similarity = 0.5 < 0.6).
        low_probe = np.zeros(512, dtype=np.float32)
        low_probe[0] = 0.5
        low_probe[2] = float(np.sqrt(1 - 0.25))
        res = self._post_scan(_FakeScanService(probe_embedding=low_probe, real_service=self.real_service))
        self.assertEqual(res.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
        self.assertEqual(res.data['detail'], 'not_recognized')

        # Ambiguous gap (sim(emp1)=0.74, sim(emp2)=0.67 -> gap=0.07 < 0.1).
        ambig = np.zeros(512, dtype=np.float32)
        ambig[0] = 0.74
        ambig[1] = 0.67
        res = self._post_scan(_FakeScanService(probe_embedding=ambig, real_service=self.real_service))
        self.assertEqual(res.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
        self.assertEqual(res.data['detail'], 'not_recognized')

        # Corrupt ciphertext for emp2 must be skipped cleanly and allow emp1 to match.
        self.bio2.encrypted_data = b'corrupt-ciphertext'
        self.bio2.save(update_fields=['encrypted_data'])
        ok_res = self._post_scan(_FakeScanService(probe_embedding=self.emb1, real_service=self.real_service))
        self.assertEqual(ok_res.status_code, status.HTTP_200_OK)
        self.assertEqual(ok_res.data['employee_name'], 'Abebe Kebede')

        # Other department employee is never matched.
        other_emb = _unit_vec(5)
        other_shift = Shift.objects.create(
            name='SecDay',
            department=self.other_dept,
            manager=self.manager,
            start_time=time(8, 0),
            end_time=time(16, 0),
            working_days=[1, 2, 3, 4, 5, 6, 7],
            grace_period=10,
        )
        ShiftAssignment.objects.create(employee=self.other_emp, shift=other_shift, start_date=self.shift_date)
        Biometrics.objects.create(
            employee=self.other_emp,
            encrypted_data=self.real_service.encrypt_embedding(other_emb),
        )
        cross_dept = self._post_scan(_FakeScanService(probe_embedding=other_emb, real_service=self.real_service))
        self.assertEqual(cross_dept.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
        self.assertEqual(cross_dept.data['detail'], 'not_recognized')

        # Deactivated employee on session.date is excluded from matching; zero enrolled -> 422.
        self.emp1.deactivated_at = self.in_open_utc
        self.emp1.save(update_fields=['deactivated_at'])
        deact_res = self._post_scan(_FakeScanService(probe_embedding=self.emb1, real_service=self.real_service))
        self.assertEqual(deact_res.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)

        self.bio1.delete()
        self.bio2.delete()
        empty_res = self._post_scan(_FakeScanService(probe_embedding=self.emb1, real_service=self.real_service))
        self.assertEqual(empty_res.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
        self.assertEqual(empty_res.data['detail'], 'not_recognized')

    def test_check_in_present_late_on_leave_and_repeat_scan(self):
        """Record check-in in ORG_TIME_ZONE, handle grace boundary/on_leave, and ignore repeats."""
        self._auth_device()
        tz = ZoneInfo('Africa/Addis_Ababa')
        exact_grace = datetime(2027, 1, 4, 8, 10, tzinfo=tz).astimezone(dt_timezone.utc)
        Leave.objects.create(
            employee=self.emp1,
            start_date=self.shift_date,
            end_date=self.shift_date,
            reason='Annual',
        )

        res1 = self._post_scan(_FakeScanService(probe_embedding=self.emb1, real_service=self.real_service), now=exact_grace)
        self.assertEqual(res1.status_code, status.HTTP_200_OK)
        self.assertEqual(
            res1.data,
            {
                'result': 'recorded',
                'employee_name': 'Abebe Kebede',
                'type': 'in',
                'time': exact_grace.astimezone(tz).isoformat(),
                'flags': ['on_leave', 'incomplete'],
            },
        )
        self.assertTrue(res1.data['time'].endswith('+03:00'))
        rec1 = Record.objects.get(employee=self.emp1, shift=self.shift, date=self.shift_date)
        self.assertEqual(rec1.status, Record.Status.PRESENT)
        self.assertEqual(AttendanceEvent.objects.filter(employee=self.emp1).count(), 1)
        self.assertEqual(Audit.objects.count(), 0)

        # Repeat scan returns first timestamp and appends no second event.
        later = datetime(2027, 1, 4, 8, 12, tzinfo=tz).astimezone(dt_timezone.utc)
        res_dup = self._post_scan(_FakeScanService(probe_embedding=self.emb1, real_service=self.real_service), now=later)
        self.assertEqual(res_dup.status_code, status.HTTP_200_OK)
        self.assertEqual(res_dup.data['result'], 'already_recorded')
        self.assertEqual(res_dup.data['time'], exact_grace.astimezone(tz).isoformat())
        self.assertEqual(AttendanceEvent.objects.filter(employee=self.emp1).count(), 1)

        # Late check-in for emp2 (1 second after grace period).
        late_time = datetime(2027, 1, 4, 8, 10, 1, tzinfo=tz).astimezone(dt_timezone.utc)
        res_late = self._post_scan(_FakeScanService(probe_embedding=self.emb2, real_service=self.real_service), now=late_time)
        self.assertEqual(res_late.status_code, status.HTTP_200_OK)
        rec2 = Record.objects.get(employee=self.emp2, shift=self.shift, date=self.shift_date)
        self.assertEqual(rec2.status, Record.Status.LATE)

    def test_check_out_rules_absent_on_leave_and_missed_check_in(self):
        """Handle normal check-out, absent/on_leave preservation, and missed check-in -> present."""
        self._auth_device()
        tz = ZoneInfo('Africa/Addis_Ababa')
        out_time = datetime(2027, 1, 4, 16, 5, tzinfo=tz).astimezone(dt_timezone.utc)

        # Close check-in as missed (opened_at empty) and open check-out session.
        self.in_session.opened_at = None
        self.in_session.status = Session.Status.PENDING_REVIEW
        self.in_session.save(update_fields=['opened_at', 'status'])
        Session.objects.create(
            shift=self.shift,
            date=self.shift_date,
            type=Session.Type.OUT,
            opening_time=self.out_open_utc,
            close_time=self.out_close_utc,
            opened_at=self.out_open_utc,
            status=Session.Status.OPEN,
        )

        # Missed check-in + no record -> present, flagged incomplete.
        missed_res = self._post_scan(_FakeScanService(probe_embedding=self.emb1, real_service=self.real_service), now=out_time)
        self.assertEqual(missed_res.status_code, status.HTTP_200_OK)
        self.assertEqual(missed_res.data['flags'], ['incomplete'])
        rec1 = Record.objects.get(employee=self.emp1, shift=self.shift, date=self.shift_date)
        self.assertEqual(rec1.status, Record.Status.PRESENT)

        # Existing absent record keeps status absent, flagged incomplete.
        Record.objects.create(
            employee=self.emp2,
            shift=self.shift,
            date=self.shift_date,
            status=Record.Status.ABSENT,
        )
        absent_res = self._post_scan(_FakeScanService(probe_embedding=self.emb2, real_service=self.real_service), now=out_time)
        self.assertEqual(absent_res.status_code, status.HTTP_200_OK)
        self.assertEqual(absent_res.data['flags'], ['incomplete'])
        rec2 = Record.objects.get(employee=self.emp2, shift=self.shift, date=self.shift_date)
        self.assertEqual(rec2.status, Record.Status.ABSENT)

        # Check-out repeat returns already_recorded with original time.
        later = datetime(2027, 1, 4, 16, 15, tzinfo=tz).astimezone(dt_timezone.utc)
        dup_out = self._post_scan(_FakeScanService(probe_embedding=self.emb1, real_service=self.real_service), now=later)
        self.assertEqual(dup_out.data['result'], 'already_recorded')
        self.assertEqual(dup_out.data['time'], out_time.astimezone(tz).isoformat())

    def test_multiple_open_sessions_returns_409_notice(self):
        """Notify with 409 multiple_open_sessions when more than one open session applies."""
        self._auth_device()
        Session.objects.create(
            shift=self.shift,
            date=self.shift_date,
            type=Session.Type.OUT,
            opening_time=self.out_open_utc,
            close_time=self.out_close_utc,
            opened_at=self.out_open_utc,
            status=Session.Status.OPEN,
        )
        res = self._post_scan(_FakeScanService(probe_embedding=self.emb1, real_service=self.real_service))
        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(res.data['detail'], 'multiple_open_sessions')
        self.assertIn('manager', res.data['message'].lower())
        self.assertEqual(AttendanceEvent.objects.count(), 0)

    def test_scan_rate_limit_is_scoped_per_device(self):
        """Throttle scans per device ID (ignoring X-Forwarded-For rotation)."""
        raw_key_2 = generate_device_key()
        Device.objects.create(
            department=self.dept,
            name='Gate B',
            key_hash=hash_device_key(raw_key_2),
            active=True,
        )
        rf_settings = {
            'DEFAULT_AUTHENTICATION_CLASSES': ('rest_framework_simplejwt.authentication.JWTAuthentication',),
            'DEFAULT_PERMISSION_CLASSES': (
                'rest_framework.permissions.IsAuthenticated',
                'accounts.permissions.PasswordChangeNotRequired',
            ),
            'DEFAULT_THROTTLE_RATES': {'login': '5/minute', 'scan': '2/minute'},
            'NUM_PROXIES': 0,
        }
        with override_settings(REST_FRAMEWORK=rf_settings):
            # Rebind rate map on the throttle class for this override.
            with patch('attendance.views.DeviceScanRateThrottle.THROTTLE_RATES', {'scan': '2/minute'}):
                self._auth_device()
                self.assertEqual(
                    self._post_scan(_FakeScanService(probe_embedding=self.emb1, real_service=self.real_service)).status_code,
                    status.HTTP_200_OK,
                )
                self.assertEqual(
                    self._post_scan(_FakeScanService(probe_embedding=self.emb1, real_service=self.real_service)).status_code,
                    status.HTTP_200_OK,
                )
                self.client.credentials(
                    HTTP_AUTHORIZATION=f'Device {self.raw_device_key}',
                    HTTP_X_FORWARDED_FOR='203.0.113.99',
                )
                throttled = self._post_scan(_FakeScanService(probe_embedding=self.emb1, real_service=self.real_service))
                self.assertEqual(throttled.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

                # Second device is unaffected.
                self._auth_device(raw_key_2)
                other_dev = self._post_scan(_FakeScanService(probe_embedding=self.emb2, real_service=self.real_service))
                self.assertEqual(other_dev.status_code, status.HTTP_200_OK)


@override_settings(
    CACHES=TEST_CACHE_SETTINGS,
    BIOMETRIC_SECRET_KEY=TEST_BIOMETRIC_KEY,
    FACE_MATCH_THRESHOLD=0.6,
    FACE_MATCH_MIN_GAP=0.1,
    ORG_TIME_ZONE='Africa/Addis_Ababa',
)
class ScanConcurrencyTests(TransactionTestCase):
    """Verify twin scans serialize cleanly outside inference transactions."""

    def test_concurrent_duplicate_scans_record_once_and_extract_outside_tx(self):
        """Race two scans for the same employee: one recorded, one already_recorded, zero locks during inference."""
        cache.clear()
        bio_services.reset_face_service()
        real_service = bio_services.get_face_service()
        png_bytes = _make_real_png_bytes()

        dept = Department.objects.create(name='Ops')
        raw_key = generate_device_key()
        Device.objects.create(department=dept, name='Gate 1', key_hash=hash_device_key(raw_key), active=True)
        manager = User.objects.create_user(
            email='scan-race-mgr@example.com',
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
            working_days=[1, 2, 3, 4, 5, 6, 7],
            grace_period=10,
        )
        tz = ZoneInfo('Africa/Addis_Ababa')
        shift_date = datetime(2027, 1, 4, 8, 0, tzinfo=tz).date()
        open_utc = datetime(2027, 1, 4, 7, 45, tzinfo=tz).astimezone(dt_timezone.utc)
        close_utc = datetime(2027, 1, 4, 8, 15, tzinfo=tz).astimezone(dt_timezone.utc)
        Session.objects.create(
            shift=shift,
            date=shift_date,
            type=Session.Type.IN,
            opening_time=open_utc,
            close_time=close_utc,
            opened_at=open_utc,
            status=Session.Status.OPEN,
        )
        emp = Employee.objects.create(name='Mina', last_name='Alemu', department=dept)
        ShiftAssignment.objects.create(employee=emp, shift=shift, start_date=shift_date)
        emb = _unit_vec(0)
        Biometrics.objects.create(employee=emp, encrypted_data=real_service.encrypt_embedding(emb))

        fake_svc = _FakeScanService(probe_embedding=emb, real_service=real_service)
        url = reverse('scans-submit')
        barrier = threading.Barrier(2)
        results: list[str] = []
        results_lock = threading.Lock()
        scan_time = datetime(2027, 1, 4, 7, 55, tzinfo=tz).astimezone(dt_timezone.utc)

        def submit():
            """Submit a scan after waiting at the barrier."""
            close_old_connections()
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=f'Device {raw_key}')
            try:
                barrier.wait(timeout=5)
                upload = SimpleUploadedFile('face.png', png_bytes, content_type='image/png')
                res = client.post(url, {'image': upload}, format='multipart')
                with results_lock:
                    results.append(f'{res.status_code}:{res.data.get("result")}')
            finally:
                connection.close()

        with patch('attendance.views.get_face_service', return_value=fake_svc):
            with patch('attendance.views.timezone.now', return_value=scan_time):
                t1 = threading.Thread(target=submit)
                t2 = threading.Thread(target=submit)
                t1.start()
                t2.start()
                t1.join(timeout=10)
                t2.join(timeout=10)

        self.assertEqual(sorted(results), ['200:already_recorded', '200:recorded'])
        self.assertTrue(all(in_tx is False for in_tx in fake_svc.seen_in_atomic))
        self.assertEqual(Record.objects.filter(employee=emp).count(), 1)
        self.assertEqual(AttendanceEvent.objects.filter(employee=emp).count(), 1)
