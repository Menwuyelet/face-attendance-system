"""API tests for manager substitutions, scoping transitions, and archive/deactivate guards."""

import uuid
from datetime import datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from accounts.models import Department, Employee
from audit.models import Audit
from shifts.models import ManagerSubstitution, Shift, ShiftAssignment
from shifts.services import org_today

User = get_user_model()

TEST_CACHE_SETTINGS = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'substitutions-test-cache',
    }
}


@override_settings(CACHES=TEST_CACHE_SETTINGS)
class ManagerSubstitutionAPITests(APITestCase):
    """Verify substitution CRUD rules, auditing, access transitions, and archive/deactivate checks."""

    def setUp(self):
        """Seed roles, department, employees, and shifts for substitution tests."""
        cache.clear()
        self.password = 'Str0ng!Passphrase#2026'
        self.today = org_today()
        self.ops = Department.objects.create(name='Operations')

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
            must_change_password=False,
        )
        self.mgr_b = User.objects.create_user(
            email='mgr-b@example.com',
            password=self.password,
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
        )
        self.mgr_c = User.objects.create_user(
            email='mgr-c@example.com',
            password=self.password,
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
        )
        self.archived_mgr = User.objects.create_user(
            email='archived-mgr@example.com',
            password=self.password,
            role=User.Role.SHIFT_MANAGER,
            archived_at=timezone.now(),
            must_change_password=False,
        )

        self.emp_a = Employee.objects.create(
            name='Abebe',
            last_name='Kebede',
            department=self.ops,
        )
        self.shift_a = Shift.objects.create(
            name='Morning',
            department=self.ops,
            manager=self.mgr_a,
            start_time=time(8, 0),
            end_time=time(16, 0),
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
            check_in_opens_before=15,
            check_out_opens_after=0,
            session_duration=30,
        )
        self.shift_b = Shift.objects.create(
            name='Night',
            department=self.ops,
            manager=self.mgr_c,
            start_time=time(22, 0),
            end_time=time(6, 0),
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
            check_in_opens_before=15,
            check_out_opens_after=0,
            session_duration=30,
        )
        ShiftAssignment.objects.create(
            employee=self.emp_a,
            shift=self.shift_a,
            start_date=self.today - timedelta(days=5),
            end_date=None,
        )

    def _auth_as(self, user):
        """Authenticate as the given user and attach Bearer credentials."""
        cache.clear()
        self.client.force_authenticate(user=user)

    def _utc_midday(self, day):
        """Return a UTC datetime corresponding to 12:00 on day in ORG_TIME_ZONE."""
        tz = ZoneInfo(settings.ORG_TIME_ZONE)
        return datetime(day.year, day.month, day.day, 12, 0, tzinfo=tz).astimezone(ZoneInfo('UTC'))

    def test_substitution_endpoints_are_hr_only(self):
        """Allow only HR to list, create, update, and delete substitutions."""
        sub = ManagerSubstitution.objects.create(
            shift=self.shift_a,
            substitute=self.mgr_b,
            start_date=self.today + timedelta(days=2),
            end_date=self.today + timedelta(days=4),
            created_by=self.hr_user,
        )
        list_url = reverse('shift-substitutions-list-create', kwargs={'shift_pk': self.shift_a.pk})
        detail_url = reverse('substitutions-detail', kwargs={'pk': sub.pk})
        payload = {
            'substitute_id': str(self.mgr_b.id),
            'start_date': (self.today + timedelta(days=10)).isoformat(),
            'end_date': (self.today + timedelta(days=12)).isoformat(),
        }

        for actor in (self.admin_user, self.mgr_a, self.mgr_b):
            self._auth_as(actor)
            self.assertEqual(self.client.get(list_url).status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(self.client.post(list_url, payload, format='json').status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(
                self.client.patch(detail_url, {'end_date': (self.today + timedelta(days=5)).isoformat()}, format='json').status_code,
                status.HTTP_403_FORBIDDEN,
            )
            self.assertEqual(self.client.delete(detail_url).status_code, status.HTTP_403_FORBIDDEN)

    def test_create_list_validations_and_multi_shift_cover(self):
        """Validate substitute rules, overlaps, pagination, auditing, and multi-shift coverage."""
        self._auth_as(self.hr_user)
        url_a = reverse('shift-substitutions-list-create', kwargs={'shift_pk': self.shift_a.pk})
        url_b = reverse('shift-substitutions-list-create', kwargs={'shift_pk': self.shift_b.pk})

        # Reject regular manager as their own substitute.
        res = self.client.post(
            url_a,
            {
                'substitute_id': str(self.mgr_a.id),
                'start_date': self.today.isoformat(),
                'end_date': (self.today + timedelta(days=1)).isoformat(),
            },
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Reject non-shift_manager roles and archived shift_manager.
        for bad_user in (self.hr_user, self.admin_user, self.archived_mgr):
            res = self.client.post(
                url_a,
                {
                    'substitute_id': str(bad_user.id),
                    'start_date': self.today.isoformat(),
                    'end_date': (self.today + timedelta(days=1)).isoformat(),
                },
                format='json',
            )
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Reject start_date in the past and end_date < start_date.
        res = self.client.post(
            url_a,
            {
                'substitute_id': str(self.mgr_b.id),
                'start_date': (self.today - timedelta(days=1)).isoformat(),
                'end_date': self.today.isoformat(),
            },
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        res = self.client.post(
            url_a,
            {
                'substitute_id': str(self.mgr_b.id),
                'start_date': (self.today + timedelta(days=2)).isoformat(),
                'end_date': (self.today + timedelta(days=1)).isoformat(),
            },
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Create substitution starting today (allowed) and verify audit entry.
        res = self.client.post(
            url_a,
            {
                'substitute_id': str(self.mgr_b.id),
                'start_date': self.today.isoformat(),
                'end_date': (self.today + timedelta(days=2)).isoformat(),
            },
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data['substitute_email'], self.mgr_b.email)
        self.assertEqual(res.data['created_by_id'], str(self.hr_user.id))
        self.assertTrue(
            Audit.objects.filter(
                action='manager_substitution.created',
                entity_type='manager_substitution',
                entity_id=uuid.UUID(res.data['id']),
            ).exists()
        )

        # Reject inclusive boundary overlap on the same shift.
        overlap = self.client.post(
            url_a,
            {
                'substitute_id': str(self.mgr_c.id),
                'start_date': (self.today + timedelta(days=2)).isoformat(),
                'end_date': (self.today + timedelta(days=4)).isoformat(),
            },
            format='json',
        )
        self.assertEqual(overlap.status_code, status.HTTP_409_CONFLICT)

        # Allow same substitute on a different shift over overlapping dates.
        other_shift = self.client.post(
            url_b,
            {
                'substitute_id': str(self.mgr_b.id),
                'start_date': self.today.isoformat(),
                'end_date': (self.today + timedelta(days=2)).isoformat(),
            },
            format='json',
        )
        self.assertEqual(other_shift.status_code, status.HTTP_201_CREATED)

        # Verify paginated list and 404 on unknown shift.
        listed = self.client.get(url_a)
        self.assertEqual(listed.status_code, status.HTTP_200_OK)
        self.assertEqual(listed.data['count'], 1)
        self.assertIn('results', listed.data)
        self.assertEqual(
            self.client.get(
                reverse('shift-substitutions-list-create', kwargs={'shift_pk': uuid.uuid4()})
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_patch_and_delete_lifecycle_rules(self):
        """Enforce upcoming, ongoing, and past rules on PATCH and DELETE."""
        self._auth_as(self.hr_user)
        upcoming = ManagerSubstitution.objects.create(
            shift=self.shift_a,
            substitute=self.mgr_b,
            start_date=self.today + timedelta(days=5),
            end_date=self.today + timedelta(days=7),
            created_by=self.hr_user,
        )
        ongoing = ManagerSubstitution.objects.create(
            shift=self.shift_a,
            substitute=self.mgr_b,
            start_date=self.today,
            end_date=self.today + timedelta(days=2),
            created_by=self.hr_user,
        )
        past = ManagerSubstitution.objects.create(
            shift=self.shift_a,
            substitute=self.mgr_b,
            start_date=self.today - timedelta(days=5),
            end_date=self.today - timedelta(days=2),
            created_by=self.hr_user,
        )

        # Upcoming: can edit start_date, end_date, and substitute_id.
        upcoming_url = reverse('substitutions-detail', kwargs={'pk': upcoming.pk})
        res = self.client.patch(
            upcoming_url,
            {
                'substitute_id': str(self.mgr_c.id),
                'start_date': (self.today + timedelta(days=6)).isoformat(),
                'end_date': (self.today + timedelta(days=9)).isoformat(),
            },
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['substitute_id'], str(self.mgr_c.id))
        self.assertTrue(
            Audit.objects.filter(
                action='manager_substitution.updated',
                entity_id=upcoming.id,
            ).exists()
        )

        # Upcoming: reject moving start_date into the past, regular manager, or overlap.
        self.assertEqual(
            self.client.patch(
                upcoming_url,
                {'start_date': (self.today - timedelta(days=1)).isoformat()},
                format='json',
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.patch(
                upcoming_url,
                {'substitute_id': str(self.mgr_a.id)},
                format='json',
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.patch(
                upcoming_url,
                {'start_date': (self.today + timedelta(days=2)).isoformat()},
                format='json',
            ).status_code,
            status.HTTP_409_CONFLICT,
        )
        # Reject unknown fields.
        self.assertEqual(
            self.client.patch(upcoming_url, {'shift_id': str(self.shift_b.id)}, format='json').status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        # Ongoing: reject changing start_date, substitute_id, or end_date before today.
        ongoing_url = reverse('substitutions-detail', kwargs={'pk': ongoing.pk})
        self.assertEqual(
            self.client.patch(
                ongoing_url,
                {'start_date': (self.today + timedelta(days=1)).isoformat()},
                format='json',
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.patch(
                ongoing_url,
                {'substitute_id': str(self.mgr_c.id)},
                format='json',
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.patch(
                ongoing_url,
                {'end_date': (self.today - timedelta(days=1)).isoformat()},
                format='json',
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        # Ongoing: allow shortening/extending end_date to >= today.
        res = self.client.patch(ongoing_url, {'end_date': self.today.isoformat()}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['end_date'], self.today.isoformat())

        # Past: PATCH locked (409).
        past_url = reverse('substitutions-detail', kwargs={'pk': past.pk})
        self.assertEqual(
            self.client.patch(past_url, {'end_date': self.today.isoformat()}, format='json').status_code,
            status.HTTP_409_CONFLICT,
        )

        # DELETE: ongoing and past return 409; upcoming deletes (204) and audits.
        self.assertEqual(self.client.delete(ongoing_url).status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(self.client.delete(past_url).status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(self.client.delete(upcoming_url).status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(ManagerSubstitution.objects.filter(pk=upcoming.pk).exists())
        self.assertTrue(
            Audit.objects.filter(
                action='manager_substitution.deleted',
                entity_id=upcoming.id,
            ).exists()
        )

    def test_substitute_gains_and_loses_access_on_boundary_dates(self):
        """Transfer shift/settings/employee access cleanly to substitute and return 404 to regular manager."""
        start_day = self.today + timedelta(days=2)
        end_day = self.today + timedelta(days=4)
        ManagerSubstitution.objects.create(
            shift=self.shift_a,
            substitute=self.mgr_b,
            start_date=start_day,
            end_date=end_day,
            created_by=self.hr_user,
        )

        shifts_url = reverse('shifts-list-create')
        settings_url = reverse('shifts-session-settings', kwargs={'pk': self.shift_a.pk})
        employees_url = reverse('employees-list-create')

        def assert_has_access(actor, expected: bool):
            self._auth_as(actor)
            shift_ids = [item['id'] for item in self.client.get(shifts_url).data['results']]
            settings_res = self.client.patch(settings_url, {'grace_period': 9}, format='json')
            emp_all = self.client.get(employees_url)
            emp_filtered = self.client.get(f'{employees_url}?shift={self.shift_a.id}')

            if expected:
                self.assertIn(str(self.shift_a.id), shift_ids)
                self.assertEqual(settings_res.status_code, status.HTTP_200_OK)
                self.assertEqual([e['id'] for e in emp_all.data['results']], [str(self.emp_a.id)])
                self.assertEqual(emp_filtered.status_code, status.HTTP_200_OK)
                self.assertEqual(
                    set(emp_filtered.data['results'][0].keys()),
                    {'id', 'name', 'last_name', 'department_id', 'department_name'},
                )
            else:
                self.assertNotIn(str(self.shift_a.id), shift_ids)
                self.assertEqual(settings_res.status_code, status.HTTP_404_NOT_FOUND)
                self.assertEqual(emp_all.data['results'], [])
                self.assertEqual(emp_filtered.status_code, status.HTTP_404_NOT_FOUND)

        cases = [
            (start_day - timedelta(days=1), True, False),
            (start_day, False, True),
            (end_day, False, True),
            (end_day + timedelta(days=1), True, False),
        ]
        for day, mgr_a_has, mgr_b_has in cases:
            with self.subTest(day=day):
                with patch('shifts.services.timezone.now', return_value=self._utc_midday(day)):
                    assert_has_access(self.mgr_a, mgr_a_has)
                    assert_has_access(self.mgr_b, mgr_b_has)

    def test_archive_and_deactivate_blocked_by_current_or_future_substitution(self):
        """Block archive/deactivate with current/future substitution, allow with past-only."""
        emp_sub = Employee.objects.create(
            name='Dagmawi',
            last_name='Alemu',
            department=self.ops,
        )
        linked_sub_user = User.objects.create_user(
            email='linked-sub@example.com',
            password=self.password,
            role=User.Role.SHIFT_MANAGER,
            employee=emp_sub,
            must_change_password=False,
        )
        past_sub = ManagerSubstitution.objects.create(
            shift=self.shift_a,
            substitute=linked_sub_user,
            start_date=self.today - timedelta(days=5),
            end_date=self.today - timedelta(days=2),
            created_by=self.hr_user,
        )
        future_sub = ManagerSubstitution.objects.create(
            shift=self.shift_a,
            substitute=linked_sub_user,
            start_date=self.today + timedelta(days=2),
            end_date=self.today + timedelta(days=4),
            created_by=self.hr_user,
        )

        # Blocked on archive (admin) and deactivate (HR) while future substitution exists.
        self._auth_as(self.admin_user)
        self.assertEqual(
            self.client.post(reverse('users-archive', kwargs={'pk': linked_sub_user.pk})).status_code,
            status.HTTP_409_CONFLICT,
        )
        self._auth_as(self.hr_user)
        self.assertEqual(
            self.client.post(reverse('employees-deactivate', kwargs={'pk': emp_sub.pk})).status_code,
            status.HTTP_409_CONFLICT,
        )

        # Remove future substitution; past-only must allow deactivate (and archive linked user).
        future_sub.delete()
        self.assertTrue(ManagerSubstitution.objects.filter(pk=past_sub.pk).exists())
        res = self.client.post(reverse('employees-deactivate', kwargs={'pk': emp_sub.pk}))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        emp_sub.refresh_from_db()
        linked_sub_user.refresh_from_db()
        self.assertIsNotNone(emp_sub.deactivated_at)
        self.assertIsNotNone(linked_sub_user.archived_at)

        # Verify standalone archive also succeeds when only a past substitution exists.
        ManagerSubstitution.objects.create(
            shift=self.shift_b,
            substitute=self.mgr_b,
            start_date=self.today - timedelta(days=4),
            end_date=self.today - timedelta(days=1),
            created_by=self.hr_user,
        )
        self._auth_as(self.admin_user)
        self.assertEqual(
            self.client.post(reverse('users-archive', kwargs={'pk': self.mgr_b.pk})).status_code,
            status.HTTP_200_OK,
        )

    def test_change_shift_manager_blocked_by_current_or_future_substitution_on_same_shift(self):
        """Return 409 when changing manager_id to a user substituting on that same shift."""
        self._auth_as(self.hr_user)
        patch_url = reverse('shifts-detail', kwargs={'pk': self.shift_a.pk})

        # Current substitution on shift_a blocks changing shift_a.manager to mgr_b.
        current_sub = ManagerSubstitution.objects.create(
            shift=self.shift_a,
            substitute=self.mgr_b,
            start_date=self.today,
            end_date=self.today + timedelta(days=2),
            created_by=self.hr_user,
        )
        res = self.client.patch(patch_url, {'manager_id': str(self.mgr_b.id)}, format='json')
        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)

        # Future substitution on shift_a also blocks it.
        current_sub.delete()
        future_sub = ManagerSubstitution.objects.create(
            shift=self.shift_a,
            substitute=self.mgr_b,
            start_date=self.today + timedelta(days=3),
            end_date=self.today + timedelta(days=5),
            created_by=self.hr_user,
        )
        res = self.client.patch(patch_url, {'manager_id': str(self.mgr_b.id)}, format='json')
        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)

        # Current/future substitution on a DIFFERENT shift does not block.
        future_sub.delete()
        ManagerSubstitution.objects.create(
            shift=self.shift_b,
            substitute=self.mgr_b,
            start_date=self.today,
            end_date=self.today + timedelta(days=3),
            created_by=self.hr_user,
        )
        # Past-only substitution on shift_a also does not block.
        ManagerSubstitution.objects.create(
            shift=self.shift_a,
            substitute=self.mgr_b,
            start_date=self.today - timedelta(days=5),
            end_date=self.today - timedelta(days=1),
            created_by=self.hr_user,
        )
        res = self.client.patch(patch_url, {'manager_id': str(self.mgr_b.id)}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['manager_id'], str(self.mgr_b.id))

    def test_manager_id_and_substitute_id_require_uuid_strings(self):
        """Reject non-string or malformed UUID values for manager_id and substitute_id with 400."""
        self._auth_as(self.hr_user)
        sub = ManagerSubstitution.objects.create(
            shift=self.shift_a,
            substitute=self.mgr_b,
            start_date=self.today + timedelta(days=3),
            end_date=self.today + timedelta(days=5),
            created_by=self.hr_user,
        )
        shift_create_url = reverse('shifts-list-create')
        shift_patch_url = reverse('shifts-detail', kwargs={'pk': self.shift_a.pk})
        sub_create_url = reverse('shift-substitutions-list-create', kwargs={'shift_pk': self.shift_a.pk})
        sub_patch_url = reverse('substitutions-detail', kwargs={'pk': sub.pk})

        invalid_values = [None, 123, True, ['not-a-uuid'], {'id': str(self.mgr_b.id)}, 'not-a-uuid', '']
        for bad_value in invalid_values:
            with self.subTest(bad_value=bad_value):
                self.assertEqual(
                    self.client.post(
                        shift_create_url,
                        {
                            'name': 'Swing',
                            'department_id': str(self.ops.id),
                            'manager_id': bad_value,
                            'start_time': '12:00:00',
                            'end_time': '20:00:00',
                            'working_days': [1, 2, 3, 4, 5],
                            'grace_period': 10,
                        },
                        format='json',
                    ).status_code,
                    status.HTTP_400_BAD_REQUEST,
                )
                self.assertEqual(
                    self.client.patch(shift_patch_url, {'manager_id': bad_value}, format='json').status_code,
                    status.HTTP_400_BAD_REQUEST,
                )
                self.assertEqual(
                    self.client.post(
                        sub_create_url,
                        {
                            'substitute_id': bad_value,
                            'start_date': (self.today + timedelta(days=10)).isoformat(),
                            'end_date': (self.today + timedelta(days=12)).isoformat(),
                        },
                        format='json',
                    ).status_code,
                    status.HTTP_400_BAD_REQUEST,
                )
                self.assertEqual(
                    self.client.patch(sub_patch_url, {'substitute_id': bad_value}, format='json').status_code,
                    status.HTTP_400_BAD_REQUEST,
                )

        # Also reject a list containing a valid UUID string so no container value skips the lock.
        valid_list = [str(self.mgr_b.id)]
        self.assertEqual(
            self.client.patch(shift_patch_url, {'manager_id': valid_list}, format='json').status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.patch(sub_patch_url, {'substitute_id': valid_list}, format='json').status_code,
            status.HTTP_400_BAD_REQUEST,
        )
