"""Tests for image validation, lazy face service, biometrics API, deactivation, and concurrency."""

import io
import struct
import threading
import uuid
from datetime import date, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import close_old_connections, connection
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from accounts.models import Department, Employee
from audit.models import Audit
from biometrics import services as bio_services
from biometrics.models import Biometrics
from shifts.services import org_today

User = get_user_model()

TEST_BIOMETRIC_KEY = 'Y2ktb25seS10ZXN0LWJpb21ldHJpYy1rZXktMzItYnk='


def make_png_header_bytes(width: int, height: int) -> bytes:
    """Build minimal valid PNG magic + IHDR header bytes for parser tests."""
    ihdr_data = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    return b'\x89PNG\r\n\x1a\n' + struct.pack('>I', len(ihdr_data)) + b'IHDR' + ihdr_data + b'\x00\x00\x00\x00'


def make_jpeg_header_bytes(width: int, height: int) -> bytes:
    """Build minimal valid JPEG SOI + SOF0 marker bytes for parser tests."""
    sof0_payload = struct.pack('>BHHB', 8, height, width, 3) + (b'\x01\x11\x00' * 3)
    sof0_len = len(sof0_payload) + 2
    return b'\xff\xd8\xff\xc0' + struct.pack('>H', sof0_len) + sof0_payload + b'\xff\xd9'


class _FakeFaceService:
    """In-memory stand-in for FaceRecognitionService avoiding model downloads in tests."""

    def __init__(self, *, embedding=b'fake-emb', face_count=1, ciphertext=b'fake-fernet-ciphertext'):
        """Configure deterministic extraction and encryption outputs."""
        self.embedding = embedding
        self.face_count = face_count
        self.ciphertext = ciphertext
        self.seen_in_atomic: list[bool] = []
        self.extract_calls = 0

    def extract_embedding_with_count(self, image_bytes: bytes):
        """Record transaction state and return configured (embedding, face_count)."""
        self.extract_calls += 1
        self.seen_in_atomic.append(connection.in_atomic_block)
        return self.embedding, self.face_count

    def encrypt_embedding(self, embedding):
        """Return configured fake ciphertext bytes."""
        return self.ciphertext


class ImageValidationTests(SimpleTestCase):
    """Verify stdlib header dimension parsing, byte caps, and decode failure handling."""

    def test_png_and_jpeg_header_parsing_and_limits(self):
        """Accept valid JPEG/PNG dimensions and reject unsupported or oversized headers."""
        self.assertEqual(
            bio_services._parse_header_dimensions(make_png_header_bytes(640, 480)),
            (640, 480),
        )
        self.assertEqual(
            bio_services._parse_header_dimensions(make_jpeg_header_bytes(1920, 1080)),
            (1920, 1080),
        )

        # Exact 16 MP boundary passes; 4096x4096 (> 16 MP) and >4096 sides fail.
        bio_services._validate_dimensions(4000, 4000)
        for bad_dims in ((4097, 100), (100, 4097), (4096, 4096), (0, 100)):
            with self.assertRaises(bio_services.InvalidImageError):
                bio_services._validate_dimensions(*bad_dims)

        with self.assertRaises(bio_services.InvalidImageError):
            bio_services._parse_header_dimensions(b'GIF89a-not-allowed')
        with self.assertRaises(bio_services.InvalidImageError):
            bio_services._parse_header_dimensions(b'\x89PNG\r\n\x1a\nshort')
        with self.assertRaises(bio_services.InvalidImageError):
            bio_services._parse_header_dimensions(b'\xff\xd8\xff\xd9')

    def test_validate_and_read_image_size_and_decode_checks(self):
        """Enforce 5 MB cap (413), non-empty check, and decode validation."""
        oversized = io.BytesIO(b'x' * (bio_services.MAX_IMAGE_BYTES + 1))
        with self.assertRaises(bio_services.ImageTooLargeError):
            bio_services.validate_and_read_image(oversized)

        with self.assertRaises(bio_services.InvalidImageError):
            bio_services.validate_and_read_image(io.BytesIO(b''))

        png_bytes = make_png_header_bytes(640, 480)
        with patch('biometrics.services._decode_image_dimensions', return_value=(640, 480)):
            self.assertEqual(bio_services.validate_and_read_image(io.BytesIO(png_bytes)), png_bytes)

        with patch(
            'biometrics.services._decode_image_dimensions',
            side_effect=bio_services.InvalidImageError('Image file is unreadable or corrupted.'),
        ):
            with self.assertRaises(bio_services.InvalidImageError):
                bio_services.validate_and_read_image(io.BytesIO(png_bytes))

    @override_settings(BIOMETRIC_SECRET_KEY='')
    def test_missing_biometric_secret_key_fails_lazily(self):
        """Raise BiometricConfigError on first use when BIOMETRIC_SECRET_KEY is empty."""
        bio_services.reset_face_service()
        with self.assertRaises(bio_services.BiometricConfigError):
            bio_services.get_face_service()


@override_settings(
    BIOMETRIC_SECRET_KEY=TEST_BIOMETRIC_KEY,
    FACE_CTX_ID=-1,
    FACE_MODEL_NAME='buffalo_l',
    FACE_DET_SIZE=640,
)
class BiometricsAPITests(APITestCase):
    """Verify enrollment, replacement, consent withdrawal, scoping, auditing, and filters."""

    def setUp(self):
        """Create users for each role, department, and active/deactivated employees."""
        bio_services.reset_face_service()
        self.dept = Department.objects.create(name='Operations')
        self.admin_user = User.objects.create_user(
            email='bio-admin@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SYSTEM_ADMIN,
            must_change_password=False,
        )
        self.hr_user = User.objects.create_user(
            email='bio-hr@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.HR,
            must_change_password=False,
        )
        self.mgr_user = User.objects.create_user(
            email='bio-mgr@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
        )
        self.flagged_admin = User.objects.create_user(
            email='bio-flagged@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SYSTEM_ADMIN,
            must_change_password=True,
        )
        self.employee = Employee.objects.create(
            name='Abebe',
            last_name='Kebede',
            department=self.dept,
        )
        self.linked_user = User.objects.create_user(
            email='abebe@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SHIFT_MANAGER,
            employee=self.employee,
            must_change_password=False,
        )
        self.deactivated_emp = Employee.objects.create(
            name='Sara',
            last_name='Tesfaye',
            department=self.dept,
            deactivated_at=timezone.now(),
        )
        self.png_bytes = make_png_header_bytes(640, 480)
        self.url = reverse('employee-biometrics', kwargs={'pk': self.employee.pk})

    def _upload(self, content: bytes | None = None, name: str = 'face.png', content_type: str = 'image/png'):
        """Create an in-memory multipart image upload."""
        return SimpleUploadedFile(name, self.png_bytes if content is None else content, content_type=content_type)

    def test_permissions_enforce_system_admin_only(self):
        """Deny anonymous (401), HR, shift_manager, and flagged admin (403) on PUT and DELETE."""
        self.client.credentials()
        self.assertEqual(self.client.put(self.url).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self.client.delete(self.url).status_code, status.HTTP_401_UNAUTHORIZED)

        for user in (self.hr_user, self.mgr_user, self.flagged_admin):
            self.client.force_authenticate(user=user)
            self.assertEqual(self.client.put(self.url).status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(self.client.delete(self.url).status_code, status.HTTP_403_FORBIDDEN)

    def test_put_validation_and_face_errors(self):
        """Validate consent, size (413), format/decode (400), deactivated (409), and face count (422)."""
        self.client.force_authenticate(user=self.admin_user)

        # Missing/false consent and missing image -> 400
        self.assertEqual(
            self.client.put(self.url, {'image': self._upload()}, format='multipart').status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.put(self.url, {'consent': 'false', 'image': self._upload()}, format='multipart').status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.put(self.url, {'consent': 'true'}, format='multipart').status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        # Deactivated employee -> 409
        deact_url = reverse('employee-biometrics', kwargs={'pk': self.deactivated_emp.pk})
        self.assertEqual(
            self.client.put(deact_url, {'consent': 'true', 'image': self._upload()}, format='multipart').status_code,
            status.HTTP_409_CONFLICT,
        )

        # > 5 MB -> 413
        big_upload = self._upload(content=b'x' * (bio_services.MAX_IMAGE_BYTES + 1))
        self.assertEqual(
            self.client.put(self.url, {'consent': 'true', 'image': big_upload}, format='multipart').status_code,
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        )

        # Wrong format / oversized dimensions -> 400
        self.assertEqual(
            self.client.put(
                self.url,
                {'consent': 'true', 'image': self._upload(content=b'GIF89a', name='x.jpg')},
                format='multipart',
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        huge_png = make_png_header_bytes(5000, 5000)
        self.assertEqual(
            self.client.put(
                self.url,
                {'consent': 'true', 'image': self._upload(content=huge_png)},
                format='multipart',
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        # Corrupt decode -> 400
        with patch(
            'biometrics.services._decode_image_dimensions',
            side_effect=bio_services.InvalidImageError('Image file is unreadable or corrupted.'),
        ):
            self.assertEqual(
                self.client.put(self.url, {'consent': 'true', 'image': self._upload()}, format='multipart').status_code,
                status.HTTP_400_BAD_REQUEST,
            )

        # 0 faces -> 422 no_face; 2 faces -> 422 multiple_faces
        with patch('biometrics.services._decode_image_dimensions', return_value=(640, 480)):
            with patch('biometrics.services.get_face_service', return_value=_FakeFaceService(embedding=None, face_count=0)):
                res = self.client.put(self.url, {'consent': 'true', 'image': self._upload()}, format='multipart')
                self.assertEqual(res.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
                self.assertEqual(res.data['detail'], 'no_face')

            with patch('biometrics.services.get_face_service', return_value=_FakeFaceService(face_count=2)):
                res = self.client.put(self.url, {'consent': 'true', 'image': self._upload()}, format='multipart')
                self.assertEqual(res.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
                self.assertEqual(res.data['detail'], 'multiple_faces')

    def test_put_enroll_and_replace_keep_consent_date_and_audit_safely(self):
        """Enroll outside atomic block, keep existing consent_date on replace, and audit without secrets."""
        self.client.force_authenticate(user=self.admin_user)
        fake_v1 = _FakeFaceService(ciphertext=b'ciphertext-v1')
        fake_v2 = _FakeFaceService(ciphertext=b'ciphertext-v2')

        with patch('biometrics.services._decode_image_dimensions', return_value=(640, 480)):
            with patch('biometrics.services.get_face_service', return_value=fake_v1):
                res = self.client.put(self.url, {'consent': 'true', 'image': self._upload()}, format='multipart')

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(set(res.data.keys()), {'employee_id', 'enrolled', 'consent_date'})
        self.assertEqual(res.data['employee_id'], str(self.employee.id))
        self.assertTrue(res.data['enrolled'])
        self.assertEqual(res.data['consent_date'], org_today().isoformat())
        self.assertEqual(fake_v1.extract_calls, 1)

        bio = Biometrics.objects.get(employee=self.employee)
        self.assertEqual(bytes(bio.encrypted_data), b'ciphertext-v1')
        enrolled_audit = Audit.objects.get(action='biometrics.enrolled', entity_id=bio.id)
        self.assertNotIn('ciphertext-v1', repr((enrolled_audit.old_value, enrolled_audit.new_value)))
        self.assertNotIn(TEST_BIOMETRIC_KEY, repr((enrolled_audit.old_value, enrolled_audit.new_value)))

        # Set an earlier consent_date; replacing must preserve it.
        earlier_date = org_today() - timedelta(days=30)
        self.employee.consent_date = earlier_date
        self.employee.save(update_fields=['consent_date'])

        with patch('biometrics.services._decode_image_dimensions', return_value=(640, 480)):
            with patch('biometrics.services.get_face_service', return_value=fake_v2):
                replace_res = self.client.put(self.url, {'consent': 'true', 'image': self._upload()}, format='multipart')

        self.assertEqual(replace_res.status_code, status.HTTP_200_OK)
        self.assertEqual(replace_res.data['consent_date'], earlier_date.isoformat())
        bio.refresh_from_db()
        self.assertEqual(bytes(bio.encrypted_data), b'ciphertext-v2')
        self.assertTrue(Audit.objects.filter(action='biometrics.replaced', entity_id=bio.id).exists())

    def test_delete_biometrics_consent_withdrawal_and_404_rules(self):
        """Withdraw consent (204), return 404 when absent or deactivated, and never delete user/employee."""
        self.client.force_authenticate(user=self.admin_user)

        # Active employee with no biometrics and no consent_date -> 404 (user/employee untouched)
        self.assertEqual(self.client.delete(self.url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertTrue(Employee.objects.filter(pk=self.employee.pk).exists())
        self.assertTrue(User.objects.filter(pk=self.linked_user.pk).exists())

        # Deactivated employee -> 404
        deact_url = reverse('employee-biometrics', kwargs={'pk': self.deactivated_emp.pk})
        self.assertEqual(self.client.delete(deact_url).status_code, status.HTTP_404_NOT_FOUND)

        # Enrolled employee -> deletes biometrics, clears consent_date, audits, returns 204
        bio = Biometrics.objects.create(employee=self.employee, encrypted_data=b'enc-bytes')
        self.employee.consent_date = date(2027, 1, 1)
        self.employee.save(update_fields=['consent_date'])

        res = self.client.delete(self.url)
        self.assertEqual(res.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Biometrics.objects.filter(pk=bio.pk).exists())
        self.employee.refresh_from_db()
        self.assertIsNone(self.employee.consent_date)
        self.assertTrue(Audit.objects.filter(action='biometrics.consent_withdrawn', entity_id=bio.id).exists())

        # Missing employee -> 404
        self.assertEqual(
            self.client.delete(reverse('employee-biometrics', kwargs={'pk': uuid.uuid4()})).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_employee_enrolled_filter_and_deactivate_deletes_biometrics(self):
        """Filter GET /employees/ by enrolled and delete biometrics atomically on deactivation."""
        bio = Biometrics.objects.create(employee=self.employee, encrypted_data=b'secret-vec')
        other = Employee.objects.create(name='Hana', last_name='Bekele', department=self.dept)

        self.client.force_authenticate(user=self.hr_user)
        list_url = reverse('employees-list-create')

        enrolled_res = self.client.get(list_url, {'enrolled': 'true'})
        self.assertEqual(enrolled_res.status_code, status.HTTP_200_OK)
        self.assertEqual([e['id'] for e in enrolled_res.data['results']], [str(self.employee.id)])

        not_enrolled_res = self.client.get(list_url, {'enrolled': 'false'})
        self.assertEqual(not_enrolled_res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            {e['id'] for e in not_enrolled_res.data['results']},
            {str(other.id), str(self.deactivated_emp.id)},
        )

        self.assertEqual(self.client.get(list_url, {'enrolled': 'invalid'}).status_code, status.HTTP_400_BAD_REQUEST)

        # Deactivating employee deletes biometrics in the same transaction and audits without bytes.
        deact_res = self.client.post(reverse('employees-deactivate', kwargs={'pk': self.employee.pk}))
        self.assertEqual(deact_res.status_code, status.HTTP_200_OK)
        self.assertFalse(Biometrics.objects.filter(pk=bio.pk).exists())
        del_audit = Audit.objects.get(action='biometrics.deleted', entity_id=bio.id)
        self.assertNotIn('secret-vec', repr((del_audit.old_value, del_audit.new_value)))

    @override_settings(BIOMETRIC_SECRET_KEY='')
    def test_put_returns_503_when_biometric_key_unconfigured(self):
        """Return 503 cleanly when BIOMETRIC_SECRET_KEY is missing instead of failing at startup."""
        bio_services.reset_face_service()
        self.client.force_authenticate(user=self.admin_user)
        with patch('biometrics.services._decode_image_dimensions', return_value=(640, 480)):
            res = self.client.put(self.url, {'consent': 'true', 'image': self._upload()}, format='multipart')
        self.assertEqual(res.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)


@override_settings(BIOMETRIC_SECRET_KEY=TEST_BIOMETRIC_KEY)
class BiometricsConcurrencyTests(TransactionTestCase):
    """Verify employee row locking ensures deactivated employees never retain biometrics."""

    def test_concurrent_enroll_versus_deactivate_leaves_no_biometrics(self):
        """Race PUT biometrics against POST deactivate; deactivated employee must end with zero biometrics."""
        dept = Department.objects.create(name='Ops')
        admin_user = User.objects.create_user(
            email='bio-race-admin@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SYSTEM_ADMIN,
            must_change_password=False,
        )
        hr_user = User.objects.create_user(
            email='bio-race-hr@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.HR,
            must_change_password=False,
        )
        employee = Employee.objects.create(name='Mina', last_name='Alemu', department=dept)
        enroll_url = reverse('employee-biometrics', kwargs={'pk': employee.pk})
        deactivate_url = reverse('employees-deactivate', kwargs={'pk': employee.pk})
        png_bytes = make_png_header_bytes(640, 480)
        fake_svc = _FakeFaceService(ciphertext=b'race-ciphertext')

        barrier = threading.Barrier(2)
        outcomes: dict[str, int] = {}
        outcomes_lock = threading.Lock()

        def run_enroll():
            """Call PUT biometrics concurrently after waiting at the barrier."""
            close_old_connections()
            client = APIClient()
            client.force_authenticate(user=admin_user)
            try:
                barrier.wait(timeout=5)
                upload = SimpleUploadedFile('face.png', png_bytes, content_type='image/png')
                res = client.put(enroll_url, {'consent': 'true', 'image': upload}, format='multipart')
                with outcomes_lock:
                    outcomes['enroll'] = res.status_code
            finally:
                connection.close()

        def run_deactivate():
            """Call POST employee deactivate concurrently after waiting at the barrier."""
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

        with patch('biometrics.services._decode_image_dimensions', return_value=(640, 480)):
            with patch('biometrics.services.get_face_service', return_value=fake_svc):
                t1 = threading.Thread(target=run_enroll)
                t2 = threading.Thread(target=run_deactivate)
                t1.start()
                t2.start()
                t1.join(timeout=10)
                t2.join(timeout=10)

        self.assertEqual(outcomes['deactivate'], status.HTTP_200_OK)
        self.assertIn(outcomes['enroll'], (status.HTTP_200_OK, status.HTTP_409_CONFLICT))
        self.assertTrue(all(in_tx is False for in_tx in fake_svc.seen_in_atomic))
        employee.refresh_from_db()
        self.assertIsNotNone(employee.deactivated_at)
        self.assertFalse(Biometrics.objects.filter(employee=employee).exists())
