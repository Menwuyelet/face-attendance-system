"""Tests for GET /api/v1/audit/ permissions, role scoping, filters, and pagination."""

import uuid
from datetime import date, time

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from audit.models import Audit

User = get_user_model()


class AuditListAPITests(APITestCase):
    """Verify audit endpoint permissions, HR vs admin scoping, filters, and worker actor support."""

    def setUp(self):
        """Seed roles and representative audit entries across entity types and actors."""
        password = 'Str0ng!Passphrase#2026'
        self.admin_user = User.objects.create_user(
            email='audit-admin@example.com',
            password=password,
            role=User.Role.SYSTEM_ADMIN,
            must_change_password=False,
        )
        self.hr_user = User.objects.create_user(
            email='audit-hr@example.com',
            password=password,
            role=User.Role.HR,
            must_change_password=False,
        )
        self.mgr_user = User.objects.create_user(
            email='audit-mgr@example.com',
            password=password,
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
        )
        self.flagged_hr = User.objects.create_user(
            email='audit-flagged@example.com',
            password=password,
            role=User.Role.HR,
            must_change_password=True,
        )

        self.url = reverse('audit-list')
        self.d1 = date(2027, 1, 1)
        self.d2 = date(2027, 1, 2)

        self.user_entry = Audit.objects.create(
            actor=self.admin_user,
            action='user.created',
            date=self.d1,
            time=time(9, 0),
            entity_type='user',
            entity_id=uuid.uuid4(),
        )
        self.device_entry = Audit.objects.create(
            actor=self.admin_user,
            action='device.created',
            date=self.d1,
            time=time(10, 0),
            entity_type='device',
            entity_id=uuid.uuid4(),
        )
        self.bio_entry = Audit.objects.create(
            actor=self.admin_user,
            action='biometrics.enrolled',
            date=self.d2,
            time=time(11, 0),
            entity_type='biometrics',
            entity_id=uuid.uuid4(),
        )
        self.session_entry = Audit.objects.create(
            actor=None,
            action='session.opened',
            date=self.d2,
            time=time(12, 0),
            entity_type='session',
            entity_id=uuid.uuid4(),
            reason='worker: session opened on schedule',
        )
        self.record_entry = Audit.objects.create(
            actor=self.hr_user,
            action='record.corrected',
            date=self.d2,
            time=time(13, 0),
            entity_type='record',
            entity_id=uuid.uuid4(),
            reason='Manual adjustment',
        )

    def test_permissions(self):
        """Deny anonymous (401), shift_manager (403), and flagged users (403)."""
        self.client.credentials()
        self.assertEqual(self.client.get(self.url).status_code, status.HTTP_401_UNAUTHORIZED)

        for user in (self.mgr_user, self.flagged_hr):
            self.client.force_authenticate(user=user)
            self.assertEqual(self.client.get(self.url).status_code, status.HTTP_403_FORBIDDEN)

    def test_hr_sees_all_and_admin_sees_user_device_biometrics_only(self):
        """Scope admin to user, device, and biometrics entries while HR sees all entries."""
        self.client.force_authenticate(user=self.hr_user)
        hr_res = self.client.get(self.url)
        self.assertEqual(hr_res.status_code, status.HTTP_200_OK)
        self.assertEqual(hr_res.data['count'], 5)
        self.assertEqual(
            set(hr_res.data['results'][0].keys()),
            {
                'id', 'actor_id', 'actor_email', 'action', 'date',
                'time', 'entity_type', 'entity_id', 'old_value', 'new_value', 'reason',
            },
        )

        self.client.force_authenticate(user=self.admin_user)
        admin_res = self.client.get(self.url)
        self.assertEqual(admin_res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            {item['id'] for item in admin_res.data['results']},
            {str(self.user_entry.id), str(self.device_entry.id), str(self.bio_entry.id)},
        )

        # Admin filtering for an out-of-scope entity_type gets empty 200 (no leak).
        hidden_res = self.client.get(self.url, {'entity_type': 'session'})
        self.assertEqual(hidden_res.status_code, status.HTTP_200_OK)
        self.assertEqual(hidden_res.data['count'], 0)

    def test_filters_and_worker_actor_and_validation(self):
        """Filter by entity_type, entity_id, actor (UUID and worker), and date; reject invalid input."""
        self.client.force_authenticate(user=self.hr_user)

        by_type = self.client.get(self.url, {'entity_type': 'record'})
        self.assertEqual([i['id'] for i in by_type.data['results']], [str(self.record_entry.id)])

        by_entity_id = self.client.get(self.url, {'entity_id': str(self.device_entry.entity_id)})
        self.assertEqual([i['id'] for i in by_entity_id.data['results']], [str(self.device_entry.id)])

        by_worker = self.client.get(self.url, {'actor': 'worker'})
        self.assertEqual(by_worker.status_code, status.HTTP_200_OK)
        self.assertEqual([i['id'] for i in by_worker.data['results']], [str(self.session_entry.id)])
        self.assertIsNone(by_worker.data['results'][0]['actor_id'])
        self.assertIsNone(by_worker.data['results'][0]['actor_email'])

        by_actor_uuid = self.client.get(self.url, {'actor': str(self.hr_user.id)})
        self.assertEqual([i['id'] for i in by_actor_uuid.data['results']], [str(self.record_entry.id)])

        by_date = self.client.get(self.url, {'date': self.d1.isoformat()})
        self.assertEqual(
            {i['id'] for i in by_date.data['results']},
            {str(self.user_entry.id), str(self.device_entry.id)},
        )

        self.assertEqual(self.client.get(self.url, {'entity_id': 'bad'}).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.client.get(self.url, {'actor': 'bad'}).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.client.get(self.url, {'date': '2027-99-99'}).status_code, status.HTTP_400_BAD_REQUEST)

    def test_pagination(self):
        """Enforce shared pagination (default 50, max 100)."""
        Audit.objects.bulk_create([
            Audit(
                actor=self.hr_user,
                action='record.updated',
                date=self.d2,
                time=time(14, 0),
                entity_type='record',
                entity_id=uuid.uuid4(),
            )
            for _ in range(105)
        ])
        self.client.force_authenticate(user=self.hr_user)
        default_res = self.client.get(self.url)
        self.assertEqual(default_res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(default_res.data['results']), 50)
        self.assertIsNotNone(default_res.data['next'])

        capped_res = self.client.get(self.url, {'page_size': 500})
        self.assertEqual(len(capped_res.data['results']), 100)
