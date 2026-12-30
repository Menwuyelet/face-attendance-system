"""API tests for sessions, manual entries, review/approval, records, and approve/finalize races."""

import threading
import uuid
from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import close_old_connections, connection
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from accounts.models import Department, Employee
from attendance.models import AttendanceEvent, Record, Session
from attendance.services import finalize_session
from attendance.tasks import mark_check_in_absences
from audit.models import Audit
from leaves.models import Leave
from shifts.models import ManagerSubstitution, Shift, ShiftAssignment
from shifts.services import org_today

User = get_user_model()

TEST_CACHE_SETTINGS = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'attendance-api-test-cache',
    }
}


@override_settings(CACHES=TEST_CACHE_SETTINGS)
class SessionAndRecordAPITests(APITestCase):
    """Verify session lifecycle endpoints, scoping, manual entries, and record corrections."""

    def setUp(self):
        """Seed roles, department, employees, shifts, and assignments."""
        cache.clear()
        self.password = 'Str0ng!Passphrase#2026'
        self.today = org_today()
        self.now = timezone.now()
        self.ops = Department.objects.create(name='Operations')

        self.emp_mgr_a = Employee.objects.create(
            name='Manager',
            last_name='Alpha',
            department=self.ops,
        )
        self.emp_a = Employee.objects.create(
            name='Abebe',
            last_name='Kebede',
            department=self.ops,
        )
        self.emp_b = Employee.objects.create(
            name='Hana',
            last_name='Tadesse',
            department=self.ops,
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
        self.mgr_a = User.objects.create_user(
            email='mgr-a@example.com',
            password=self.password,
            role=User.Role.SHIFT_MANAGER,
            employee=self.emp_mgr_a,
            must_change_password=False,
        )
        self.mgr_b = User.objects.create_user(
            email='mgr-b@example.com',
            password=self.password,
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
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
            name='Evening',
            department=self.ops,
            manager=self.mgr_b,
            start_time=time(16, 0),
            end_time=time(23, 0),
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
            check_in_opens_before=15,
            check_out_opens_after=0,
            session_duration=30,
        )

        ShiftAssignment.objects.create(
            employee=self.emp_mgr_a,
            shift=self.shift_a,
            start_date=self.today - timedelta(days=10),
        )
        ShiftAssignment.objects.create(
            employee=self.emp_a,
            shift=self.shift_a,
            start_date=self.today - timedelta(days=10),
        )
        ShiftAssignment.objects.create(
            employee=self.emp_b,
            shift=self.shift_b,
            start_date=self.today - timedelta(days=10),
        )

    def _auth_as(self, user):
        """Authenticate test client as user."""
        cache.clear()
        self.client.force_authenticate(user=user)

    def test_admin_denied_on_all_session_and_record_endpoints(self):
        """Deny system_admin (403) across session and record endpoints."""
        session = Session.objects.create(
            shift=self.shift_a,
            date=self.today,
            type=Session.Type.IN,
            opening_time=self.now + timedelta(hours=1),
            close_time=self.now + timedelta(hours=2),
        )
        record = Record.objects.create(
            shift=self.shift_a,
            date=self.today,
            employee=self.emp_a,
            status=Record.Status.ABSENT,
        )
        self._auth_as(self.admin_user)
        self.assertEqual(self.client.get(reverse('sessions-list-create')).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post(reverse('sessions-list-create'), {}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.get(reverse('sessions-detail', kwargs={'pk': session.pk})).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.patch(reverse('sessions-detail', kwargs={'pk': session.pk}), {}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post(reverse('sessions-open', kwargs={'pk': session.pk})).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post(reverse('sessions-close', kwargs={'pk': session.pk})).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post(reverse('sessions-approve', kwargs={'pk': session.pk})).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post(reverse('sessions-manual-entries', kwargs={'pk': session.pk}), {}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.get(reverse('records-list')).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.patch(reverse('records-detail', kwargs={'pk': record.pk}), {}, format='json').status_code, status.HTTP_403_FORBIDDEN)

    def test_create_session_status_by_time_notice_overlap_and_duplicate(self):
        """Create scheduled/open/missed sessions, enforce -7..+2 day bounds, emit notice, and reject conflicts."""
        self._auth_as(self.hr_user)
        url = reverse('sessions-list-create')
        future_day = self.today + timedelta(days=2)

        # Date bounds: reject < 7 days ago and > 2 days ahead (400).
        for bad_date in (self.today - timedelta(days=8), self.today + timedelta(days=3)):
            with self.subTest(bad_date=bad_date):
                res_bad = self.client.post(
                    url,
                    {
                        'shift_id': str(self.shift_a.id),
                        'date': bad_date.isoformat(),
                        'type': 'in',
                    },
                    format='json',
                )
                self.assertEqual(res_bad.status_code, status.HTTP_400_BAD_REQUEST)

        # Future window within +2 days -> scheduled.
        res_sched = self.client.post(
            url,
            {
                'shift_id': str(self.shift_a.id),
                'date': future_day.isoformat(),
                'type': 'in',
                'opening_time': (self.now + timedelta(hours=2)).isoformat(),
                'close_time': (self.now + timedelta(hours=3)).isoformat(),
            },
            format='json',
        )
        self.assertEqual(res_sched.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res_sched.data['status'], Session.Status.SCHEDULED)
        self.assertTrue(Audit.objects.filter(action='session.created', entity_id=uuid.UUID(res_sched.data['id'])).exists())

        # Duplicate -> 409.
        dup = self.client.post(
            url,
            {
                'shift_id': str(self.shift_a.id),
                'date': future_day.isoformat(),
                'type': 'in',
                'opening_time': (self.now + timedelta(hours=5)).isoformat(),
                'close_time': (self.now + timedelta(hours=6)).isoformat(),
            },
            format='json',
        )
        self.assertEqual(dup.status_code, status.HTTP_409_CONFLICT)

        # Overlap with sibling OUT session -> 409.
        overlap = self.client.post(
            url,
            {
                'shift_id': str(self.shift_a.id),
                'date': future_day.isoformat(),
                'type': 'out',
                'opening_time': (self.now + timedelta(hours=2, minutes=30)).isoformat(),
                'close_time': (self.now + timedelta(hours=4)).isoformat(),
            },
            format='json',
        )
        self.assertEqual(overlap.status_code, status.HTTP_409_CONFLICT)

        # Window spanning now -> open with opened_at set.
        res_open = self.client.post(
            url,
            {
                'shift_id': str(self.shift_a.id),
                'date': self.today.isoformat(),
                'type': 'in',
                'opening_time': (self.now - timedelta(minutes=10)).isoformat(),
                'close_time': (self.now + timedelta(minutes=20)).isoformat(),
            },
            format='json',
        )
        self.assertEqual(res_open.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res_open.data['status'], Session.Status.OPEN)
        self.assertIsNotNone(res_open.data['opened_at'])

        # Past window on a recent weekend (within 7 days ago) -> missed (pending_review, no absence job) + warning notice.
        weekend = self.today - timedelta(days=1)
        while weekend.isoweekday() != 6:
            weekend -= timedelta(days=1)
        enqueued: list[str] = []
        with patch.object(mark_check_in_absences, 'delay', side_effect=lambda sid: enqueued.append(sid)):
            with self.captureOnCommitCallbacks(execute=True):
                res_missed = self.client.post(
                    url,
                    {
                        'shift_id': str(self.shift_b.id),
                        'date': weekend.isoformat(),
                        'type': 'in',
                        'opening_time': (self.now - timedelta(hours=2)).isoformat(),
                        'close_time': (self.now - timedelta(hours=1)).isoformat(),
                    },
                    format='json',
                )
        self.assertEqual(res_missed.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res_missed.data['status'], Session.Status.PENDING_REVIEW)
        self.assertIsNone(res_missed.data['opened_at'])
        self.assertIsNone(res_missed.data['closed_at'])
        self.assertIsNotNone(res_missed.data['pending_review_at'])
        self.assertTrue(res_missed.data['is_missed'])
        self.assertTrue(res_missed.data['warnings'])
        self.assertEqual(enqueued, [])

        # Strict boundary: 7 days ago is accepted.
        res_edge_past = self.client.post(
            url,
            {
                'shift_id': str(self.shift_b.id),
                'date': (self.today - timedelta(days=7)).isoformat(),
                'type': 'out',
                'opening_time': (self.now - timedelta(hours=10)).isoformat(),
                'close_time': (self.now - timedelta(hours=9)).isoformat(),
            },
            format='json',
        )
        self.assertEqual(res_edge_past.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res_edge_past.data['status'], Session.Status.PENDING_REVIEW)
        self.assertIsNone(res_edge_past.data['closed_at'])

        # Strict UUID validation on shift_id.
        for bad_id in (None, 123, [str(self.shift_a.id)], 'not-a-uuid'):
            with self.subTest(bad_id=bad_id):
                res = self.client.post(
                    url,
                    {'shift_id': bad_id, 'date': self.today.isoformat(), 'type': 'out'},
                    format='json',
                )
                self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_edit_open_close_approve_lifecycle_and_scoping(self):
        """Enforce time-edit, manual open/close, HR approve 403, substitution scoping 404, and audits."""
        planned_open = self.now + timedelta(hours=1)
        planned_close = self.now + timedelta(hours=2)
        s_in = Session.objects.create(
            shift=self.shift_a,
            date=self.today,
            type=Session.Type.IN,
            opening_time=planned_open,
            close_time=planned_close,
        )
        detail_url = reverse('sessions-detail', kwargs={'pk': s_in.pk})
        open_url = reverse('sessions-open', kwargs={'pk': s_in.pk})
        close_url = reverse('sessions-close', kwargs={'pk': s_in.pk})
        approve_url = reverse('sessions-approve', kwargs={'pk': s_in.pk})

        # mgr_b cannot view/edit/open/close/approve mgr_a's session (404).
        self._auth_as(self.mgr_b)
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.client.patch(detail_url, {'close_time': (self.now + timedelta(hours=3)).isoformat()}, format='json').status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.client.post(open_url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.client.post(close_url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.client.post(approve_url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.client.get(f"{reverse('sessions-list-create')}?shift={self.shift_a.id}&date={self.today.isoformat()}").status_code,
            status.HTTP_404_NOT_FOUND,
        )

        # Scheduled: reject past times (400); allow editing opening_time and close_time (200).
        self._auth_as(self.mgr_a)
        self.assertEqual(
            self.client.patch(detail_url, {'opening_time': (self.now - timedelta(minutes=5)).isoformat()}, format='json').status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        new_open = self.now + timedelta(hours=1, minutes=15)
        new_close = self.now + timedelta(hours=2, minutes=15)
        res = self.client.patch(
            detail_url,
            {'opening_time': new_open.isoformat(), 'close_time': new_close.isoformat()},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        # Manual open > 60 minutes before planned opening_time -> 409.
        self.assertEqual(self.client.post(open_url).status_code, status.HTTP_409_CONFLICT)

        # Move opening_time within 60 minutes (exact 60-minute boundary allowed) and open manually.
        within_window_open = self.now + timedelta(minutes=60)
        within_window_close = self.now + timedelta(hours=2, minutes=15)
        with patch('attendance.views.timezone.now', return_value=self.now):
            res = self.client.patch(
                detail_url,
                {'opening_time': within_window_open.isoformat(), 'close_time': within_window_close.isoformat()},
                format='json',
            )
            self.assertEqual(res.status_code, status.HTTP_200_OK)

            # Manual open keeps planned times and stores opened_at.
            res = self.client.post(open_url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['status'], Session.Status.OPEN)
        self.assertIsNotNone(res.data['opened_at'])
        s_in.refresh_from_db()
        self.assertEqual(s_in.opening_time, within_window_open)

        # Open: reject editing opening_time or past close_time; allow extending close_time.
        self.assertEqual(
            self.client.patch(detail_url, {'opening_time': (self.now + timedelta(hours=3)).isoformat()}, format='json').status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.patch(detail_url, {'close_time': (self.now - timedelta(minutes=1)).isoformat()}, format='json').status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        extended = self.now + timedelta(hours=3)
        self.assertEqual(
            self.client.patch(detail_url, {'close_time': extended.isoformat()}, format='json').status_code,
            status.HTTP_200_OK,
        )

        # Manual close keeps planned close_time, stores closed_at, enqueues absence once.
        enqueued: list[str] = []
        with patch.object(mark_check_in_absences, 'delay', side_effect=lambda sid: enqueued.append(sid)):
            with self.captureOnCommitCallbacks(execute=True):
                res = self.client.post(close_url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['status'], Session.Status.CLOSED)
        self.assertEqual(enqueued, [str(s_in.id)])

        # Editing times after closed -> 409; approving before pending_review -> 409.
        self.assertEqual(
            self.client.patch(detail_url, {'close_time': (self.now + timedelta(hours=4)).isoformat()}, format='json').status_code,
            status.HTTP_409_CONFLICT,
        )
        self.assertEqual(self.client.post(approve_url).status_code, status.HTTP_409_CONFLICT)

        # Move to pending_review; HR gets 403 on approve.
        s_in.status = Session.Status.PENDING_REVIEW
        s_in.pending_review_at = self.now
        s_in.save(update_fields=['status', 'pending_review_at'])
        self._auth_as(self.hr_user)
        self.assertEqual(self.client.post(approve_url).status_code, status.HTTP_403_FORBIDDEN)

        # Substitute takes over today -> regular mgr_a gets 404, substitute mgr_b approves (200).
        ManagerSubstitution.objects.create(
            shift=self.shift_a,
            substitute=self.mgr_b,
            start_date=self.today,
            end_date=self.today,
            created_by=self.hr_user,
        )
        self._auth_as(self.mgr_a)
        self.assertEqual(self.client.post(approve_url).status_code, status.HTTP_404_NOT_FOUND)
        self._auth_as(self.mgr_b)
        approved = self.client.post(approve_url)
        self.assertEqual(approved.status_code, status.HTTP_200_OK)
        self.assertEqual(approved.data['status'], Session.Status.APPROVED)
        self.assertEqual(approved.data['approved_by_id'], str(self.mgr_b.id))
        self.assertIsNotNone(approved.data['approved_at'])
        # Re-approving -> 409.
        self.assertEqual(self.client.post(approve_url).status_code, status.HTTP_409_CONFLICT)

    def test_manual_entries_lateness_absent_checkout_missed_leave_and_corrections(self):
        """Test manual check-in/out rules, exact grace boundary, self-entry 403, filters, and HR correction."""
        # Use a fixed day in the past (still within 24h? No, set now explicitly).
        base = datetime(2027, 1, 4, 10, 0, tzinfo=dt_timezone.utc)
        shift_day = date(2027, 1, 4)
        # shift_a: 08:00..16:00, grace=10 -> check-in opens 07:45 UTC (ORG_TIME_ZONE=UTC).
        s_in = Session.objects.create(
            shift=self.shift_a,
            date=shift_day,
            type=Session.Type.IN,
            opening_time=datetime(2027, 1, 4, 7, 45, tzinfo=dt_timezone.utc),
            close_time=datetime(2027, 1, 4, 8, 15, tzinfo=dt_timezone.utc),
            opened_at=datetime(2027, 1, 4, 7, 45, tzinfo=dt_timezone.utc),
            closed_at=datetime(2027, 1, 4, 8, 15, tzinfo=dt_timezone.utc),
            pending_review_at=datetime(2027, 1, 4, 8, 16, tzinfo=dt_timezone.utc),
            status=Session.Status.PENDING_REVIEW,
        )
        s_out = Session.objects.create(
            shift=self.shift_a,
            date=shift_day,
            type=Session.Type.OUT,
            opening_time=datetime(2027, 1, 4, 16, 0, tzinfo=dt_timezone.utc),
            close_time=datetime(2027, 1, 4, 16, 30, tzinfo=dt_timezone.utc),
            opened_at=None,
            status=Session.Status.PENDING_REVIEW,
            pending_review_at=datetime(2027, 1, 4, 16, 31, tzinfo=dt_timezone.utc),
        )
        # Existing absent record for emp_a (shift_a), leave covering emp_a on shift_day.
        Record.objects.create(
            shift=self.shift_a,
            date=shift_day,
            employee=self.emp_a,
            status=Record.Status.ABSENT,
        )
        Leave.objects.create(
            employee=self.emp_a,
            start_date=shift_day,
            end_date=shift_day,
            reason='Approved leave',
        )
        # Make sure assignments cover shift_day.
        ShiftAssignment.objects.filter(employee__in=[self.emp_a, self.emp_mgr_a]).update(start_date=date(2027, 1, 1))
        emp_c = Employee.objects.create(name='Dawit', last_name='M', department=self.ops)
        emp_d = Employee.objects.create(name='Sara', last_name='N', department=self.ops)
        ShiftAssignment.objects.create(employee=emp_c, shift=self.shift_a, start_date=date(2027, 1, 1))
        ShiftAssignment.objects.create(employee=emp_d, shift=self.shift_a, start_date=date(2027, 1, 1))

        in_url = reverse('sessions-manual-entries', kwargs={'pk': s_in.pk})
        out_url = reverse('sessions-manual-entries', kwargs={'pk': s_out.pk})

        with patch('attendance.views.timezone.now', return_value=base):
            # mgr_a self-attendance -> 403.
            self._auth_as(self.mgr_a)
            res_self = self.client.post(
                in_url,
                {
                    'employee_id': str(self.emp_mgr_a.id),
                    'occurred_at': datetime(2027, 1, 4, 8, 5, tzinfo=dt_timezone.utc).isoformat(),
                    'reason': 'Self entry',
                },
                format='json',
            )
            self.assertEqual(res_self.status_code, status.HTTP_403_FORBIDDEN)

            # Future occurred_at -> 400.
            res_future = self.client.post(
                in_url,
                {
                    'employee_id': str(self.emp_a.id),
                    'occurred_at': (base + timedelta(minutes=5)).isoformat(),
                    'reason': 'Future',
                },
                format='json',
            )
            self.assertEqual(res_future.status_code, status.HTTP_400_BAD_REQUEST)

            # Exact start_time + grace_period (08:10:00) changes absent -> present and derives on_leave_conflict=True.
            res_exact = self.client.post(
                in_url,
                {
                    'employee_id': str(self.emp_a.id),
                    'occurred_at': datetime(2027, 1, 4, 8, 10, 0, tzinfo=dt_timezone.utc).isoformat(),
                    'reason': 'Camera offline',
                },
                format='json',
            )
            self.assertEqual(res_exact.status_code, status.HTTP_201_CREATED)
            self.assertEqual(res_exact.data['record']['status'], Record.Status.PRESENT)
            self.assertTrue(res_exact.data['record']['is_incomplete'])
            self.assertTrue(res_exact.data['record']['on_leave_conflict'])

            # Duplicate check-in -> 409.
            res_dup = self.client.post(
                in_url,
                {
                    'employee_id': str(self.emp_a.id),
                    'occurred_at': datetime(2027, 1, 4, 8, 12, 0, tzinfo=dt_timezone.utc).isoformat(),
                    'reason': 'Retry',
                },
                format='json',
            )
            self.assertEqual(res_dup.status_code, status.HTTP_409_CONFLICT)

            # Existing absent record with check-out only -> stays absent, is_incomplete=True.
            Record.objects.create(
                shift=self.shift_a,
                date=shift_day,
                employee=emp_c,
                status=Record.Status.ABSENT,
            )
            res_abs_out = self.client.post(
                out_url,
                {
                    'employee_id': str(emp_c.id),
                    'occurred_at': datetime(2027, 1, 4, 9, 30, 0, tzinfo=dt_timezone.utc).isoformat(),
                    'reason': 'Left early',
                },
                format='json',
            )
            self.assertEqual(res_abs_out.status_code, status.HTTP_201_CREATED)
            self.assertEqual(res_abs_out.data['record']['status'], Record.Status.ABSENT)
            self.assertTrue(res_abs_out.data['record']['is_incomplete'])

            # No existing record on check-out when check-in was opened -> created as absent, is_incomplete=True.
            res_no_in = self.client.post(
                out_url,
                {
                    'employee_id': str(emp_d.id),
                    'occurred_at': datetime(2027, 1, 4, 9, 45, 0, tzinfo=dt_timezone.utc).isoformat(),
                    'reason': 'No check-in recorded',
                },
                format='json',
            )
            self.assertEqual(res_no_in.status_code, status.HTTP_201_CREATED)
            self.assertEqual(res_no_in.data['record']['status'], Record.Status.ABSENT)
            self.assertTrue(res_no_in.data['record']['is_incomplete'])

            # Approved session blocks mgr (409) while HR can still enter (201) at 08:10:01 -> late.
            s_in.status = Session.Status.APPROVED
            s_in.save(update_fields=['status'])
            self.assertEqual(
                self.client.post(
                    in_url,
                    {
                        'employee_id': str(self.emp_mgr_a.id),
                        'occurred_at': datetime(2027, 1, 4, 8, 10, 1, tzinfo=dt_timezone.utc).isoformat(),
                        'reason': 'After approval',
                    },
                    format='json',
                ).status_code,
                status.HTTP_403_FORBIDDEN,
            )
            self.assertEqual(
                self.client.post(
                    in_url,
                    {
                        'employee_id': str(emp_d.id),
                        'occurred_at': datetime(2027, 1, 4, 8, 10, 1, tzinfo=dt_timezone.utc).isoformat(),
                        'reason': 'After approval',
                    },
                    format='json',
                ).status_code,
                status.HTTP_409_CONFLICT,
            )

            self._auth_as(self.hr_user)
            res_hr_mgr = self.client.post(
                in_url,
                {
                    'employee_id': str(self.emp_mgr_a.id),
                    'occurred_at': datetime(2027, 1, 4, 8, 10, 1, tzinfo=dt_timezone.utc).isoformat(),
                    'reason': 'HR manual entry for manager',
                },
                format='json',
            )
            self.assertEqual(res_hr_mgr.status_code, status.HTTP_201_CREATED)
            self.assertEqual(res_hr_mgr.data['record']['status'], Record.Status.LATE)
            self.assertTrue(res_hr_mgr.data['record']['is_manager'])

        # Verify GET /records/ filters (incomplete, is_manager, shift) and GET /sessions/{id}/ detail.
        rec_url = reverse('records-list')
        only_mgr = self.client.get(f'{rec_url}?date={shift_day.isoformat()}&is_manager=true')
        self.assertEqual([r['employee_id'] for r in only_mgr.data['results']], [str(self.emp_mgr_a.id)])
        non_mgr = self.client.get(f'{rec_url}?date={shift_day.isoformat()}&is_manager=false')
        self.assertEqual(non_mgr.data['count'], 3)
        only_inc = self.client.get(f'{rec_url}?date={shift_day.isoformat()}&incomplete=true')
        self.assertEqual(only_inc.data['count'], 4)

        # HR corrects emp_a record with required reason (no extra AttendanceEvent created).
        rec_a_id = res_exact.data['record']['id']
        event_count_before = AttendanceEvent.objects.count()
        rec_patch_url = reverse('records-detail', kwargs={'pk': rec_a_id})
        self._auth_as(self.mgr_a)
        self.assertEqual(self.client.patch(rec_patch_url, {'status': 'late', 'reason': 'No'}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self._auth_as(self.hr_user)
        self.assertEqual(self.client.patch(rec_patch_url, {'status': 'late'}, format='json').status_code, status.HTTP_400_BAD_REQUEST)
        corrected = self.client.patch(
            rec_patch_url,
            {
                'status': 'present',
                'check_out_at': datetime(2027, 1, 4, 16, 0, tzinfo=dt_timezone.utc).isoformat(),
                'reason': 'Confirmed departure time',
            },
            format='json',
        )
        self.assertEqual(corrected.status_code, status.HTTP_200_OK)
        self.assertFalse(corrected.data['is_incomplete'])
        self.assertEqual(AttendanceEvent.objects.count(), event_count_before)
        self.assertTrue(
            Audit.objects.filter(
                action='record.corrected',
                entity_id=uuid.UUID(rec_a_id),
                reason='Confirmed departure time',
            ).exists()
        )

        # GET /sessions/{id}/ returns records and events.
        detail = self.client.get(reverse('sessions-detail', kwargs={'pk': s_in.pk}))
        self.assertEqual(detail.status_code, status.HTTP_200_OK)
        self.assertEqual(len(detail.data['records']), 4)
        self.assertEqual(len(detail.data['events']), 2)

    def test_manual_checkout_without_record_leave_and_missed_checkin_rules(self):
        """Create check-out-only records as on_leave, present (missed/missing check-in), or absent."""
        base = datetime(2027, 1, 4, 17, 0, tzinfo=dt_timezone.utc)
        shift_day = date(2027, 1, 4)

        emp_leave = Employee.objects.create(name='Leave', last_name='User', department=self.ops)
        emp_missed = Employee.objects.create(name='Missed', last_name='User', department=self.ops)
        emp_missing = Employee.objects.create(name='NoIn', last_name='User', department=self.ops)
        for emp in (emp_leave, emp_missed):
            ShiftAssignment.objects.create(employee=emp, shift=self.shift_a, start_date=date(2027, 1, 1))
        ShiftAssignment.objects.create(employee=emp_missing, shift=self.shift_b, start_date=date(2027, 1, 1))
        Leave.objects.create(employee=emp_leave, start_date=shift_day, end_date=shift_day, reason='Sick leave')

        # shift_a check-in was missed (opened_at empty and past close_time).
        Session.objects.create(
            shift=self.shift_a,
            date=shift_day,
            type=Session.Type.IN,
            opening_time=datetime(2027, 1, 4, 7, 45, tzinfo=dt_timezone.utc),
            close_time=datetime(2027, 1, 4, 8, 15, tzinfo=dt_timezone.utc),
            opened_at=None,
            pending_review_at=datetime(2027, 1, 4, 8, 16, tzinfo=dt_timezone.utc),
            status=Session.Status.PENDING_REVIEW,
        )
        s_out_a = Session.objects.create(
            shift=self.shift_a,
            date=shift_day,
            type=Session.Type.OUT,
            opening_time=datetime(2027, 1, 4, 16, 0, tzinfo=dt_timezone.utc),
            close_time=datetime(2027, 1, 4, 16, 30, tzinfo=dt_timezone.utc),
            opened_at=datetime(2027, 1, 4, 16, 0, tzinfo=dt_timezone.utc),
            closed_at=datetime(2027, 1, 4, 16, 30, tzinfo=dt_timezone.utc),
            pending_review_at=datetime(2027, 1, 4, 16, 31, tzinfo=dt_timezone.utc),
            status=Session.Status.PENDING_REVIEW,
        )
        # shift_b has NO check-in session at all.
        s_out_b = Session.objects.create(
            shift=self.shift_b,
            date=shift_day,
            type=Session.Type.OUT,
            opening_time=datetime(2027, 1, 4, 16, 0, tzinfo=dt_timezone.utc),
            close_time=datetime(2027, 1, 4, 16, 30, tzinfo=dt_timezone.utc),
            opened_at=datetime(2027, 1, 4, 16, 0, tzinfo=dt_timezone.utc),
            closed_at=datetime(2027, 1, 4, 16, 30, tzinfo=dt_timezone.utc),
            pending_review_at=datetime(2027, 1, 4, 16, 31, tzinfo=dt_timezone.utc),
            status=Session.Status.PENDING_REVIEW,
        )

        self._auth_as(self.hr_user)
        with patch('attendance.views.timezone.now', return_value=base):
            # Leave covers date -> on_leave.
            res_leave = self.client.post(
                reverse('sessions-manual-entries', kwargs={'pk': s_out_a.pk}),
                {
                    'employee_id': str(emp_leave.id),
                    'occurred_at': datetime(2027, 1, 4, 16, 15, tzinfo=dt_timezone.utc).isoformat(),
                    'reason': 'Stopped by office',
                },
                format='json',
            )
            self.assertEqual(res_leave.status_code, status.HTTP_201_CREATED)
            self.assertEqual(res_leave.data['record']['status'], Record.Status.ON_LEAVE)
            self.assertTrue(res_leave.data['record']['is_incomplete'])

            # Check-in missed -> present.
            res_missed = self.client.post(
                reverse('sessions-manual-entries', kwargs={'pk': s_out_a.pk}),
                {
                    'employee_id': str(emp_missed.id),
                    'occurred_at': datetime(2027, 1, 4, 16, 15, tzinfo=dt_timezone.utc).isoformat(),
                    'reason': 'Check-in missed',
                },
                format='json',
            )
            self.assertEqual(res_missed.status_code, status.HTTP_201_CREATED)
            self.assertEqual(res_missed.data['record']['status'], Record.Status.PRESENT)
            self.assertTrue(res_missed.data['record']['is_incomplete'])

            # Check-in session does not exist -> present.
            res_missing = self.client.post(
                reverse('sessions-manual-entries', kwargs={'pk': s_out_b.pk}),
                {
                    'employee_id': str(emp_missing.id),
                    'occurred_at': datetime(2027, 1, 4, 16, 15, tzinfo=dt_timezone.utc).isoformat(),
                    'reason': 'No check-in session',
                },
                format='json',
            )
            self.assertEqual(res_missing.status_code, status.HTTP_201_CREATED)
            self.assertEqual(res_missing.data['record']['status'], Record.Status.PRESENT)
            self.assertTrue(res_missing.data['record']['is_incomplete'])


class SessionApproveFinalizeConcurrencyTests(TransactionTestCase):
    """Verify row locking ensures approve and 48h finalize cannot both succeed."""

    def test_concurrent_approve_versus_finalize_allows_only_one(self):
        """Race manager approval against the 48-hour finalization helper."""
        dept = Department.objects.create(name='Ops')
        manager = User.objects.create_user(
            email='conc-app-mgr@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
        )
        shift = Shift.objects.create(
            name='Morning',
            department=dept,
            manager=manager,
            start_time=time(8, 0),
            end_time=time(16, 0),
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
        )
        now = datetime(2027, 1, 6, 12, 0, tzinfo=dt_timezone.utc)
        session = Session.objects.create(
            shift=shift,
            date=date(2027, 1, 4),
            type=Session.Type.IN,
            opening_time=now - timedelta(hours=50),
            close_time=now - timedelta(hours=49),
            opened_at=now - timedelta(hours=50),
            closed_at=now - timedelta(hours=49),
            pending_review_at=now - timedelta(hours=48),
            status=Session.Status.PENDING_REVIEW,
        )
        approve_url = reverse('sessions-approve', kwargs={'pk': session.pk})
        barrier = threading.Barrier(2)
        outcomes: dict[str, object] = {}
        lock = threading.Lock()

        def run_approve():
            close_old_connections()
            client = APIClient()
            client.force_authenticate(user=manager)
            try:
                barrier.wait(timeout=5)
                res = client.post(approve_url)
                with lock:
                    outcomes['approve'] = res.status_code
            finally:
                connection.close()

        def run_finalize():
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                changed = finalize_session(session.id, now)
                with lock:
                    outcomes['finalize'] = changed
            finally:
                connection.close()

        t1 = threading.Thread(target=run_approve)
        t2 = threading.Thread(target=run_finalize)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertIn(
            (outcomes['approve'], outcomes['finalize']),
            ((status.HTTP_200_OK, False), (status.HTTP_409_CONFLICT, True)),
        )
        session.refresh_from_db()
        self.assertIn(
            session.status,
            (Session.Status.APPROVED, Session.Status.FINALIZED_UNREVIEWED),
        )
