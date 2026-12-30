"""Tests for session scheduling, tick, absence marking, finalization, and concurrent close."""

import threading
from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase, override_settings

from accounts.models import Department, Employee
from attendance.models import Record, Session
from attendance.services import (
    close_session,
    finalize_session,
    mark_session_missed as real_mark_session_missed,
    open_session as real_open_session,
    process_check_in_absences,
)
from attendance.tasks import (
    create_upcoming_sessions,
    finalize_unreviewed_sessions,
    mark_check_in_absences,
    tick_sessions,
)
from audit.models import Audit
from leaves.models import Leave
from shifts.models import Shift, ShiftAssignment

User = get_user_model()


class AttendanceJobTests(TestCase):
    """Verify idempotency, worker audits, missed/out transitions, and re-queueing."""

    def setUp(self):
        """Seed department, manager, employees, and a weekday day shift."""
        self.dept = Department.objects.create(name='Operations')
        self.manager = User.objects.create_user(
            email='job-mgr@example.com',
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
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
            check_in_opens_before=15,
            check_out_opens_after=0,
            session_duration=30,
        )
        self.emp_present = Employee.objects.create(name='Abebe', last_name='A', department=self.dept)
        self.emp_absent = Employee.objects.create(name='Hana', last_name='B', department=self.dept)
        self.emp_leave = Employee.objects.create(name='Dawit', last_name='C', department=self.dept)
        self.emp_deact_today = Employee.objects.create(
            name='Sara',
            last_name='D',
            department=self.dept,
            deactivated_at=datetime(2027, 1, 4, 6, 0, tzinfo=dt_timezone.utc),
        )
        self.emp_deact_later = Employee.objects.create(
            name='Yonatan',
            last_name='E',
            department=self.dept,
            deactivated_at=datetime(2027, 1, 5, 6, 0, tzinfo=dt_timezone.utc),
        )

    @override_settings(ORG_TIME_ZONE='Africa/Addis_Ababa')
    def test_create_job_idempotent_skips_past_windows_and_handles_night_shift(self):
        """Run create job twice for today + 2 days, skipping passed windows and creating empty shifts."""
        Shift.objects.create(
            name='Night',
            department=self.dept,
            manager=self.manager,
            start_time=time(22, 0),
            end_time=time(6, 0),
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
        )
        # Monday 2027-01-04 08:00+03:00 (05:00 UTC): Morning IN already opened (07:45 local),
        # Morning OUT (16:00) and Night IN/OUT (21:45, Tue 06:00) are still upcoming.
        # Next 2 days: Tue (both shifts), Wed (both shifts).
        now = datetime(2027, 1, 4, 5, 0, tzinfo=dt_timezone.utc)
        with patch('attendance.services.timezone.now', return_value=now):
            first = create_upcoming_sessions()
            second = create_upcoming_sessions()

        # Mon: Morning OUT + Night IN + Night OUT = 3; Tue: 4; Wed: 4 => 11 sessions.
        self.assertEqual(first, 11)
        self.assertEqual(second, 0)
        self.assertEqual(Session.objects.count(), 11)
        self.assertFalse(
            Session.objects.filter(shift=self.shift, date=date(2027, 1, 4), type=Session.Type.IN).exists()
        )
        # Worker audit entries use actor=None and mark worker in reason.
        audits = Audit.objects.filter(action='session.created')
        self.assertEqual(audits.count(), 11)
        self.assertTrue(all(a.actor_id is None and a.reason.startswith('worker:') for a in audits))

    def test_tick_job_opens_closes_marks_missed_requeues_once_and_runs_twice(self):
        """Advance due sessions, skip absences on missed, flag out sessions, and requeue stuck closed once."""
        base = datetime(2027, 1, 4, 8, 0, tzinfo=dt_timezone.utc)

        # Due to open (scheduled, opening <= now < close).
        s_open = Session.objects.create(
            shift=self.shift,
            date=date(2027, 1, 4),
            type=Session.Type.IN,
            opening_time=base - timedelta(minutes=5),
            close_time=base + timedelta(minutes=25),
        )
        # Missed (scheduled, close <= now, opened_at empty).
        s_missed = Session.objects.create(
            shift=self.shift,
            date=date(2027, 1, 1),
            type=Session.Type.IN,
            opening_time=base - timedelta(days=3, minutes=30),
            close_time=base - timedelta(days=3),
        )
        # Open check-in due to close -> closed + enqueue absence once on commit.
        s_close_in = Session.objects.create(
            shift=self.shift,
            date=date(2027, 1, 2),
            type=Session.Type.IN,
            opening_time=base - timedelta(days=2, minutes=30),
            close_time=base - timedelta(days=2),
            opened_at=base - timedelta(days=2, minutes=30),
            status=Session.Status.OPEN,
        )
        # Open check-out due to close -> pending_review directly.
        s_close_out = Session.objects.create(
            shift=self.shift,
            date=date(2027, 1, 2),
            type=Session.Type.OUT,
            opening_time=base - timedelta(days=2, minutes=30),
            close_time=base - timedelta(days=2),
            opened_at=base - timedelta(days=2, minutes=30),
            status=Session.Status.OPEN,
        )
        # Existing check-in without check-out -> remains incomplete after OUT closes.
        r_incomplete = Record.objects.create(
            shift=self.shift,
            date=date(2027, 1, 2),
            employee=self.emp_present,
            status=Record.Status.PRESENT,
            check_in_at=base - timedelta(days=2, minutes=20),
        )
        # Previously stuck closed check-in session -> re-queued immediately once.
        s_stuck = Session.objects.create(
            shift=self.shift,
            date=date(2027, 1, 3),
            type=Session.Type.IN,
            opening_time=base - timedelta(days=1, minutes=30),
            close_time=base - timedelta(days=1),
            opened_at=base - timedelta(days=1, minutes=30),
            closed_at=base - timedelta(days=1),
            status=Session.Status.CLOSED,
        )

        enqueued: list[str] = []
        with patch('attendance.tasks.timezone.now', return_value=base):
            with patch.object(mark_check_in_absences, 'delay', side_effect=lambda sid: enqueued.append(sid)):
                with self.captureOnCommitCallbacks(execute=True):
                    stats_1 = tick_sessions()
                # Second tick with no further changes: s_close_in and s_stuck still closed -> re-queued once each.
                with self.captureOnCommitCallbacks(execute=True):
                    stats_2 = tick_sessions()

        self.assertEqual(stats_1, {'missed': 1, 'opened': 1, 'closed': 2, 'requeued': 1})
        # In the first tick, s_stuck (requeued) and s_close_in (on_commit) are queued ONCE each.
        self.assertEqual(sorted(enqueued[:2]), sorted([str(s_close_in.id), str(s_stuck.id)]))
        self.assertEqual(len(enqueued[:2]), 2)
        # In the second tick, no transitions repeat; stuck closed sessions are re-queued once each.
        self.assertEqual(stats_2, {'missed': 0, 'opened': 0, 'closed': 0, 'requeued': 2})

        s_open.refresh_from_db()
        s_missed.refresh_from_db()
        s_close_in.refresh_from_db()
        s_close_out.refresh_from_db()
        self.assertEqual(s_open.status, Session.Status.OPEN)
        self.assertEqual(s_missed.status, Session.Status.PENDING_REVIEW)
        self.assertIsNone(s_missed.opened_at)
        self.assertIsNone(s_missed.closed_at)
        self.assertTrue(s_missed.is_missed)
        self.assertEqual(s_close_in.status, Session.Status.CLOSED)
        self.assertEqual(s_close_in.closed_at, base)
        self.assertEqual(s_close_out.status, Session.Status.PENDING_REVIEW)
        self.assertIsNotNone(s_close_out.closed_at)
        self.assertIsNotNone(s_close_out.pending_review_at)
        self.assertTrue(r_incomplete.is_incomplete)
        self.assertEqual(Record.objects.filter(date=date(2027, 1, 1)).count(), 0)

    def test_absence_job_respects_assignments_deactivation_leave_and_is_idempotent(self):
        """Mark missing employees absent/on_leave without overwriting and skip deactivated from date."""
        session_day = date(2027, 1, 4)
        for emp in (
            self.emp_present,
            self.emp_absent,
            self.emp_leave,
            self.emp_deact_today,
            self.emp_deact_later,
        ):
            ShiftAssignment.objects.create(
                employee=emp,
                shift=self.shift,
                start_date=date(2027, 1, 1),
                end_date=None,
            )

        Leave.objects.create(
            employee=self.emp_leave,
            start_date=session_day,
            end_date=session_day + timedelta(days=1),
            reason='Annual leave',
        )
        # Existing record must never be overwritten.
        now = datetime(2027, 1, 4, 9, 0, tzinfo=dt_timezone.utc)
        existing = Record.objects.create(
            shift=self.shift,
            date=session_day,
            employee=self.emp_present,
            status=Record.Status.LATE,
            check_in_at=now - timedelta(minutes=45),
        )
        session = Session.objects.create(
            shift=self.shift,
            date=session_day,
            type=Session.Type.IN,
            opening_time=now - timedelta(hours=1),
            close_time=now - timedelta(minutes=30),
            opened_at=now - timedelta(hours=1),
            closed_at=now - timedelta(minutes=30),
            status=Session.Status.CLOSED,
        )

        first = process_check_in_absences(session.id, now)
        second = process_check_in_absences(session.id, now)

        # Created for emp_absent, emp_leave, and emp_deact_later (deactivated AFTER session_day).
        # Skipped emp_present (existing) and emp_deact_today (deactivated ON session_day).
        self.assertEqual(first, 3)
        self.assertEqual(second, 0)

        existing.refresh_from_db()
        self.assertEqual(existing.status, Record.Status.LATE)
        self.assertEqual(
            Record.objects.get(employee=self.emp_absent, shift=self.shift, date=session_day).status,
            Record.Status.ABSENT,
        )
        self.assertEqual(
            Record.objects.get(employee=self.emp_leave, shift=self.shift, date=session_day).status,
            Record.Status.ON_LEAVE,
        )
        self.assertEqual(
            Record.objects.get(employee=self.emp_deact_later, shift=self.shift, date=session_day).status,
            Record.Status.ABSENT,
        )
        self.assertFalse(
            Record.objects.filter(employee=self.emp_deact_today, shift=self.shift, date=session_day).exists()
        )
        session.refresh_from_db()
        self.assertEqual(session.status, Session.Status.PENDING_REVIEW)
        self.assertEqual(session.pending_review_at, now)

        # Running task directly again is a no-op.
        self.assertEqual(mark_check_in_absences(str(session.id)), 0)

    def test_finalize_job_48h_boundary_and_idempotent(self):
        """Finalize only pending_review sessions >= 48 hours after pending_review_at."""
        now = datetime(2027, 1, 6, 10, 0, tzinfo=dt_timezone.utc)
        due = Session.objects.create(
            shift=self.shift,
            date=date(2027, 1, 4),
            type=Session.Type.IN,
            opening_time=now - timedelta(hours=50),
            close_time=now - timedelta(hours=49),
            opened_at=now - timedelta(hours=50),
            closed_at=now - timedelta(hours=49),
            pending_review_at=now - timedelta(hours=48),
            status=Session.Status.PENDING_REVIEW,
        )
        not_due = Session.objects.create(
            shift=self.shift,
            date=date(2027, 1, 4),
            type=Session.Type.OUT,
            opening_time=now - timedelta(hours=49),
            close_time=now - timedelta(hours=48),
            opened_at=now - timedelta(hours=49),
            closed_at=now - timedelta(hours=48),
            pending_review_at=now - timedelta(hours=47, minutes=59),
            status=Session.Status.PENDING_REVIEW,
        )

        with patch('attendance.tasks.timezone.now', return_value=now):
            first = finalize_unreviewed_sessions()
            second = finalize_unreviewed_sessions()

        self.assertEqual(first, 1)
        self.assertEqual(second, 0)
        due.refresh_from_db()
        not_due.refresh_from_db()
        self.assertEqual(due.status, Session.Status.FINALIZED_UNREVIEWED)
        self.assertEqual(not_due.status, Session.Status.PENDING_REVIEW)
        self.assertFalse(finalize_session(due.id, now))

class TickErrorHandlingTests(TransactionTestCase):
    """Verify tick_sessions logs per-session failures (including on_commit enqueue) and continues."""

    def test_tick_job_logs_and_continues_on_per_session_errors(self):
        """Log per-session failures with session ID and continue processing all remaining sessions."""
        dept = Department.objects.create(name='Operations')
        manager = User.objects.create_user(
            email='err-mgr@example.com',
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
        other_shift = Shift.objects.create(
            name='Afternoon',
            department=dept,
            manager=manager,
            start_time=time(13, 0),
            end_time=time(21, 0),
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
        )
        base = datetime(2027, 1, 4, 8, 0, tzinfo=dt_timezone.utc)

        m_fail = Session.objects.create(
            shift=shift,
            date=date(2027, 1, 1),
            type=Session.Type.IN,
            opening_time=base - timedelta(days=3, minutes=30),
            close_time=base - timedelta(days=3),
        )
        m_ok = Session.objects.create(
            shift=other_shift,
            date=date(2027, 1, 1),
            type=Session.Type.IN,
            opening_time=base - timedelta(days=3, minutes=30),
            close_time=base - timedelta(days=3),
        )
        o_fail = Session.objects.create(
            shift=shift,
            date=date(2027, 1, 4),
            type=Session.Type.IN,
            opening_time=base - timedelta(minutes=5),
            close_time=base + timedelta(minutes=25),
        )
        o_ok = Session.objects.create(
            shift=other_shift,
            date=date(2027, 1, 4),
            type=Session.Type.IN,
            opening_time=base - timedelta(minutes=5),
            close_time=base + timedelta(minutes=25),
        )
        c_fail = Session.objects.create(
            shift=shift,
            date=date(2027, 1, 2),
            type=Session.Type.IN,
            opening_time=base - timedelta(days=2, minutes=30),
            close_time=base - timedelta(days=2),
            opened_at=base - timedelta(days=2, minutes=30),
            status=Session.Status.OPEN,
        )
        c_ok = Session.objects.create(
            shift=other_shift,
            date=date(2027, 1, 2),
            type=Session.Type.IN,
            opening_time=base - timedelta(days=2, minutes=30),
            close_time=base - timedelta(days=2),
            opened_at=base - timedelta(days=2, minutes=30),
            status=Session.Status.OPEN,
        )
        q_fail = Session.objects.create(
            shift=shift,
            date=date(2027, 1, 3),
            type=Session.Type.IN,
            opening_time=base - timedelta(days=1, minutes=30),
            close_time=base - timedelta(days=1),
            opened_at=base - timedelta(days=1, minutes=30),
            closed_at=base - timedelta(days=1),
            status=Session.Status.CLOSED,
        )
        q_ok = Session.objects.create(
            shift=other_shift,
            date=date(2027, 1, 3),
            type=Session.Type.IN,
            opening_time=base - timedelta(days=1, minutes=30),
            close_time=base - timedelta(days=1),
            opened_at=base - timedelta(days=1, minutes=30),
            closed_at=base - timedelta(days=1),
            status=Session.Status.CLOSED,
        )

        def flaky_missed(sid, now):
            if sid == m_fail.id:
                raise RuntimeError('missed boom')
            return real_mark_session_missed(sid, now)

        def flaky_open(sid, now):
            if sid == o_fail.id:
                raise RuntimeError('open boom')
            return real_open_session(sid, now)

        enqueued: list[str] = []

        def flaky_delay(sid: str):
            if sid in (str(c_fail.id), str(q_fail.id)):
                raise RuntimeError(f'broker boom for {sid}')
            enqueued.append(sid)

        with patch('attendance.tasks.timezone.now', return_value=base):
            with patch('attendance.tasks.mark_session_missed', side_effect=flaky_missed):
                with patch('attendance.tasks.open_session', side_effect=flaky_open):
                    with patch.object(mark_check_in_absences, 'delay', side_effect=flaky_delay):
                        with self.assertLogs('attendance.tasks', level='ERROR') as logs:
                            stats = tick_sessions()

        self.assertEqual(stats, {'missed': 1, 'opened': 1, 'closed': 1, 'requeued': 1})
        self.assertEqual(sorted(enqueued), sorted([str(c_ok.id), str(q_ok.id)]))

        m_ok.refresh_from_db()
        m_fail.refresh_from_db()
        o_ok.refresh_from_db()
        o_fail.refresh_from_db()
        c_ok.refresh_from_db()
        c_fail.refresh_from_db()
        self.assertEqual(m_ok.status, Session.Status.PENDING_REVIEW)
        self.assertEqual(m_fail.status, Session.Status.SCHEDULED)
        self.assertEqual(o_ok.status, Session.Status.OPEN)
        self.assertEqual(o_fail.status, Session.Status.SCHEDULED)
        self.assertEqual(c_ok.status, Session.Status.CLOSED)
        self.assertEqual(c_fail.status, Session.Status.CLOSED)

        combined_logs = '\n'.join(logs.output)
        for bad in (m_fail, o_fail, c_fail, q_fail):
            self.assertIn(str(bad.id), combined_logs)


class SessionCloseConcurrencyTests(TransactionTestCase):
    """Verify row locking ensures concurrent closes transition and enqueue exactly once."""

    def test_concurrent_close_transitions_and_enqueues_once(self):
        """Race two threads closing the same open check-in session."""
        dept = Department.objects.create(name='Ops')
        manager = User.objects.create_user(
            email='conc-close-mgr@example.com',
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
        now = datetime(2027, 1, 4, 9, 0, tzinfo=dt_timezone.utc)
        session = Session.objects.create(
            shift=shift,
            date=date(2027, 1, 4),
            type=Session.Type.IN,
            opening_time=now - timedelta(minutes=30),
            close_time=now - timedelta(minutes=1),
            opened_at=now - timedelta(minutes=30),
            status=Session.Status.OPEN,
        )

        barrier = threading.Barrier(2)
        results: list[bool] = []
        enqueued: list[str] = []
        lock = threading.Lock()

        def worker():
            """Attempt to close the session concurrently after hitting the barrier."""
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                changed = close_session(
                    session.id,
                    now,
                    enqueue_absences=lambda sid: enqueued.append(sid),
                )
                with lock:
                    results.append(changed)
            finally:
                connection.close()

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(enqueued, [str(session.id)])
        session.refresh_from_db()
        self.assertEqual(session.status, Session.Status.CLOSED)
        self.assertEqual(Audit.objects.filter(action='session.closed', entity_id=session.id).count(), 1)
