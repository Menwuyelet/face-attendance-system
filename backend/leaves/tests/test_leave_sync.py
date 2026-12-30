"""Tests for transactional leave/record sync, manager approval cutoffs, and leave-vs-absence races."""

import threading
import uuid
from datetime import date, datetime, time, timedelta, timezone as dt_timezone

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import close_old_connections, connection
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from accounts.models import Department, Employee
from attendance.models import Record, Session
from attendance.services import process_check_in_absences
from audit.models import Audit
from leaves.models import Leave
from shifts.models import Shift, ShiftAssignment
from shifts.services import org_today

User = get_user_model()

TEST_CACHE_SETTINGS = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'leave-sync-test-cache',
    }
}


@override_settings(CACHES=TEST_CACHE_SETTINGS)
class LeaveRecordSyncTests(APITestCase):
    """Verify leave create/edit/delete sync rules and manager post-approval/finalization cutoffs."""

    def setUp(self):
        """Seed department, HR, manager, employees, shift, and assignment."""
        cache.clear()
        self.password = 'Str0ng!Passphrase#2026'
        self.today = org_today()
        self.ops = Department.objects.create(name='Operations')
        self.hr_user = User.objects.create_user(
            email='sync-hr@example.com',
            password=self.password,
            role=User.Role.HR,
            must_change_password=False,
        )
        self.mgr = User.objects.create_user(
            email='sync-mgr@example.com',
            password=self.password,
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
        )
        self.emp = Employee.objects.create(name='Abebe', last_name='Kebede', department=self.ops)
        self.shift = Shift.objects.create(
            name='Morning',
            department=self.ops,
            manager=self.mgr,
            start_time=time(8, 0),
            end_time=time(16, 0),
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
        )
        ShiftAssignment.objects.create(
            employee=self.emp,
            shift=self.shift,
            start_date=self.today - timedelta(days=20),
        )

    def _auth_as(self, user):
        """Authenticate test client as user."""
        cache.clear()
        self.client.force_authenticate(user=user)

    def _make_check_in_session(self, day: date, status_value: str, *, missed: bool = False) -> Session:
        """Create a check-in session on day with the requested status and opened_at."""
        open_dt = datetime(day.year, day.month, day.day, 7, 45, tzinfo=dt_timezone.utc)
        close_dt = open_dt + timedelta(minutes=30)
        return Session.objects.create(
            shift=self.shift,
            date=day,
            type=Session.Type.IN,
            opening_time=open_dt,
            close_time=close_dt,
            opened_at=None if missed else open_dt,
            closed_at=None if missed else close_dt,
            pending_review_at=close_dt if status_value != Session.Status.OPEN else None,
            status=status_value,
        )

    def test_create_edit_shorten_extend_move_and_delete_against_all_record_statuses(self):
        """Sync absent <-> on_leave across create/shorten/extend/move/delete without changing present/late."""
        self._auth_as(self.hr_user)
        d = [self.today + timedelta(days=i) for i in range(6)]
        # Make sure sessions exist as pending_review (not missed) for d[0..5].
        for day in d:
            self._make_check_in_session(day, Session.Status.PENDING_REVIEW, missed=False)

        r0 = Record.objects.create(shift=self.shift, date=d[0], employee=self.emp, status=Record.Status.ABSENT)
        r1 = Record.objects.create(shift=self.shift, date=d[1], employee=self.emp, status=Record.Status.ON_LEAVE)
        r2 = Record.objects.create(
            shift=self.shift,
            date=d[2],
            employee=self.emp,
            status=Record.Status.PRESENT,
            check_in_at=datetime(d[2].year, d[2].month, d[2].day, 8, 0, tzinfo=dt_timezone.utc),
        )
        r3 = Record.objects.create(
            shift=self.shift,
            date=d[3],
            employee=self.emp,
            status=Record.Status.LATE,
            check_in_at=datetime(d[3].year, d[3].month, d[3].day, 8, 20, tzinfo=dt_timezone.utc),
        )
        r4 = Record.objects.create(shift=self.shift, date=d[4], employee=self.emp, status=Record.Status.ABSENT)
        r5 = Record.objects.create(shift=self.shift, date=d[5], employee=self.emp, status=Record.Status.ABSENT)

        # CREATE over d[0]..d[3]: absent -> on_leave; on_leave, present, late unchanged.
        created = self.client.post(
            reverse('leaves-list-create'),
            {
                'employee_id': str(self.emp.id),
                'start_date': d[0].isoformat(),
                'end_date': d[3].isoformat(),
                'reason': 'Medical leave',
            },
            format='json',
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED)
        leave_id = uuid.UUID(created.data['id'])
        detail_url = reverse('leaves-detail', kwargs={'pk': leave_id})

        for rec, expected in ((r0, 'on_leave'), (r1, 'on_leave'), (r2, 'present'), (r3, 'late')):
            rec.refresh_from_db()
            self.assertEqual(rec.status, expected)
        self.assertTrue(
            Audit.objects.filter(
                action='record.updated',
                entity_id=r0.id,
                reason='Medical leave',
            ).exists()
        )

        # SHORTEN to d[1]..d[3]: d[0] reverts on_leave -> absent.
        res = self.client.patch(
            detail_url,
            {'start_date': d[1].isoformat(), 'reason': 'Shortened leave'},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        r0.refresh_from_db()
        self.assertEqual(r0.status, Record.Status.ABSENT)
        self.assertTrue(
            Audit.objects.filter(
                action='record.updated',
                entity_id=r0.id,
                reason='Shortened leave',
            ).exists()
        )

        # EXTEND to d[1]..d[4]: d[4] switches absent -> on_leave.
        res = self.client.patch(
            detail_url,
            {'end_date': d[4].isoformat(), 'reason': 'Extended leave'},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        r4.refresh_from_db()
        self.assertEqual(r4.status, Record.Status.ON_LEAVE)

        # MOVE to d[4]..d[5]: d[1] reverts -> absent, d[5] switches -> on_leave, d[2]/d[3] unchanged.
        res = self.client.patch(
            detail_url,
            {'start_date': d[4].isoformat(), 'end_date': d[5].isoformat(), 'reason': 'Moved leave'},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        for rec, expected in (
            (r1, 'absent'),
            (r2, 'present'),
            (r3, 'late'),
            (r4, 'on_leave'),
            (r5, 'on_leave'),
        ):
            rec.refresh_from_db()
            self.assertEqual(rec.status, expected)

        # DELETE without reason -> defaults record.updated audit reason to 'leave deleted'.
        res = self.client.delete(detail_url)
        self.assertEqual(res.status_code, status.HTTP_204_NO_CONTENT)
        r4.refresh_from_db()
        r5.refresh_from_db()
        self.assertEqual(r4.status, Record.Status.ABSENT)
        self.assertEqual(r5.status, Record.Status.ABSENT)
        self.assertTrue(
            Audit.objects.filter(
                action='record.updated',
                entity_id=r4.id,
                reason='leave deleted',
            ).exists()
        )

    def test_delete_on_leave_with_checkout_uses_shared_missed_rule(self):
        """Revert on_leave with check_out_at to present when check-in was missed/missing, else absent."""
        self._auth_as(self.hr_user)
        d_opened = self.today
        d_missed = self.today + timedelta(days=1)
        d_missing = self.today + timedelta(days=2)

        self._make_check_in_session(d_opened, Session.Status.PENDING_REVIEW, missed=False)
        # Missed check-in (opened_at empty and past close_time).
        Session.objects.create(
            shift=self.shift,
            date=d_missed,
            type=Session.Type.IN,
            opening_time=datetime(2020, 1, 1, 7, 45, tzinfo=dt_timezone.utc),
            close_time=datetime(2020, 1, 1, 8, 15, tzinfo=dt_timezone.utc),
            opened_at=None,
            pending_review_at=datetime(2020, 1, 1, 8, 16, tzinfo=dt_timezone.utc),
            status=Session.Status.PENDING_REVIEW,
        )
        # No check-in session for d_missing at all.

        co_opened = datetime(d_opened.year, d_opened.month, d_opened.day, 16, 5, tzinfo=dt_timezone.utc)
        co_missed = datetime(d_missed.year, d_missed.month, d_missed.day, 16, 5, tzinfo=dt_timezone.utc)
        co_missing = datetime(d_missing.year, d_missing.month, d_missing.day, 16, 5, tzinfo=dt_timezone.utc)

        r_opened = Record.objects.create(shift=self.shift, date=d_opened, employee=self.emp, status=Record.Status.ON_LEAVE, check_out_at=co_opened)
        r_missed = Record.objects.create(shift=self.shift, date=d_missed, employee=self.emp, status=Record.Status.ON_LEAVE, check_out_at=co_missed)
        r_missing = Record.objects.create(shift=self.shift, date=d_missing, employee=self.emp, status=Record.Status.ON_LEAVE, check_out_at=co_missing)

        leave = Leave.objects.create(employee=self.emp, start_date=d_opened, end_date=d_missing, reason='Trip')
        res = self.client.delete(
            reverse('leaves-detail', kwargs={'pk': leave.pk}),
            {'reason': 'Trip canceled'},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_204_NO_CONTENT)

        r_opened.refresh_from_db()
        r_missed.refresh_from_db()
        r_missing.refresh_from_db()
        self.assertEqual(r_opened.status, Record.Status.ABSENT)
        self.assertEqual(r_opened.check_out_at, co_opened)
        self.assertTrue(r_opened.is_incomplete)
        self.assertEqual(r_missed.status, Record.Status.PRESENT)
        self.assertEqual(r_missed.check_out_at, co_missed)
        self.assertTrue(r_missed.is_incomplete)
        self.assertEqual(r_missing.status, Record.Status.PRESENT)
        self.assertEqual(r_missing.check_out_at, co_missing)
        self.assertTrue(r_missing.is_incomplete)
        self.assertTrue(
            Audit.objects.filter(
                action='record.updated',
                entity_id=r_missed.id,
                reason='Trip canceled',
            ).exists()
        )

    def test_manager_cutoff_after_approval_or_finalization_and_reason_only_edit(self):
        """Block mgr on added/removed approved/finalized days (409), allow reason-only edits and HR."""
        d_approved = self.today
        d_finalized = self.today + timedelta(days=1)
        d_open = self.today + timedelta(days=2)

        self._make_check_in_session(d_approved, Session.Status.APPROVED)
        self._make_check_in_session(d_finalized, Session.Status.FINALIZED_UNREVIEWED)
        self._make_check_in_session(d_open, Session.Status.PENDING_REVIEW)

        r_app = Record.objects.create(shift=self.shift, date=d_approved, employee=self.emp, status=Record.Status.ABSENT)
        r_fin = Record.objects.create(shift=self.shift, date=d_finalized, employee=self.emp, status=Record.Status.ABSENT)
        r_open = Record.objects.create(shift=self.shift, date=d_open, employee=self.emp, status=Record.Status.ABSENT)

        # mgr blocked from creating leave touching approved or finalized day (409, rolled back).
        self._auth_as(self.mgr)
        for day in (d_approved, d_finalized):
            res = self.client.post(
                reverse('leaves-list-create'),
                {
                    'employee_id': str(self.emp.id),
                    'start_date': day.isoformat(),
                    'end_date': day.isoformat(),
                    'reason': 'Blocked',
                },
                format='json',
            )
            self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(Leave.objects.count(), 0)

        # HR creates leave across all three days -> switches all three to on_leave.
        self._auth_as(self.hr_user)
        created = self.client.post(
            reverse('leaves-list-create'),
            {
                'employee_id': str(self.emp.id),
                'start_date': d_approved.isoformat(),
                'end_date': d_open.isoformat(),
                'reason': 'Original reason',
            },
            format='json',
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED)
        detail_url = reverse('leaves-detail', kwargs={'pk': created.data['id']})
        for rec in (r_app, r_fin, r_open):
            rec.refresh_from_db()
            self.assertEqual(rec.status, Record.Status.ON_LEAVE)

        # mgr CAN do a reason-only edit (empty symmetric difference).
        self._auth_as(self.mgr)
        res_reason = self.client.patch(detail_url, {'reason': 'Clarified reason'}, format='json')
        self.assertEqual(res_reason.status_code, status.HTTP_200_OK)
        self.assertEqual(res_reason.data['reason'], 'Clarified reason')

        # mgr CANNOT shorten (removing approved day) or delete (409, rolled back).
        self.assertEqual(
            self.client.patch(detail_url, {'start_date': d_finalized.isoformat()}, format='json').status_code,
            status.HTTP_409_CONFLICT,
        )
        self.assertEqual(self.client.delete(detail_url).status_code, status.HTTP_409_CONFLICT)
        self.assertTrue(Leave.objects.filter(pk=created.data['id']).exists())

        # HR can shorten/delete even on approved and finalized days.
        self._auth_as(self.hr_user)
        res_del = self.client.delete(detail_url)
        self.assertEqual(res_del.status_code, status.HTTP_204_NO_CONTENT)
        for rec in (r_app, r_fin, r_open):
            rec.refresh_from_db()
            self.assertEqual(rec.status, Record.Status.ABSENT)


class LeaveVersusAbsenceJobConcurrencyTests(TransactionTestCase):
    """Verify employee-id-ordered locking serializes leave creation against the absence job."""

    def test_concurrent_leave_create_versus_absence_job_ends_on_leave(self):
        """Race POST /leaves/ against process_check_in_absences for the same employee and date."""
        dept = Department.objects.create(name='Ops')
        hr_user = User.objects.create_user(
            email='conc-leave-hr@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.HR,
            must_change_password=False,
        )
        mgr = User.objects.create_user(
            email='conc-leave-mgr@example.com',
            password='Str0ng!Passphrase#2026',
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
        )
        emp = Employee.objects.create(name='Sara', last_name='Tadesse', department=dept)
        shift = Shift.objects.create(
            name='Morning',
            department=dept,
            manager=mgr,
            start_time=time(8, 0),
            end_time=time(16, 0),
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
        )
        session_day = org_today()
        ShiftAssignment.objects.create(
            employee=emp,
            shift=shift,
            start_date=session_day - timedelta(days=5),
        )
        open_dt = datetime(session_day.year, session_day.month, session_day.day, 7, 45, tzinfo=dt_timezone.utc)
        close_dt = open_dt + timedelta(minutes=30)
        session = Session.objects.create(
            shift=shift,
            date=session_day,
            type=Session.Type.IN,
            opening_time=open_dt,
            close_time=close_dt,
            opened_at=open_dt,
            closed_at=close_dt,
            status=Session.Status.CLOSED,
        )

        leave_url = reverse('leaves-list-create')
        barrier = threading.Barrier(2)
        outcomes: dict[str, object] = {}
        lock = threading.Lock()

        def run_leave():
            close_old_connections()
            client = APIClient()
            client.force_authenticate(user=hr_user)
            try:
                barrier.wait(timeout=5)
                res = client.post(
                    leave_url,
                    {
                        'employee_id': str(emp.id),
                        'start_date': session_day.isoformat(),
                        'end_date': session_day.isoformat(),
                        'reason': 'Emergency leave',
                    },
                    format='json',
                )
                with lock:
                    outcomes['leave'] = res.status_code
            finally:
                connection.close()

        def run_absence():
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                created = process_check_in_absences(session.id, close_dt + timedelta(minutes=1))
                with lock:
                    outcomes['absence'] = created
            finally:
                connection.close()

        t1 = threading.Thread(target=run_leave)
        t2 = threading.Thread(target=run_absence)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertEqual(outcomes['leave'], status.HTTP_201_CREATED)
        self.assertEqual(outcomes['absence'], 1)
        record = Record.objects.get(employee=emp, shift=shift, date=session_day)
        self.assertEqual(record.status, Record.Status.ON_LEAVE)
        session.refresh_from_db()
        self.assertEqual(session.status, Session.Status.PENDING_REVIEW)
