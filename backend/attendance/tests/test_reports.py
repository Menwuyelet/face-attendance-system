"""Tests for GET /api/v1/reports/attendance.csv streaming export, scoping, and escaping."""

import csv
import io
from datetime import date, datetime, time, timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from accounts.models import Department, Employee
from attendance.models import Record
from leaves.models import Leave
from shifts.models import ManagerSubstitution, Shift

User = get_user_model()


@override_settings(ORG_TIME_ZONE='Africa/Addis_Ababa')
class AttendanceCSVReportTests(APITestCase):
    """Verify CSV permissions, manager scoping with substitutions, filters, and formula safety."""

    def setUp(self):
        """Seed departments, roles, shifts, substitution, leave, and attendance records."""
        password = 'Str0ng!Passphrase#2026'
        self.dept_a = Department.objects.create(name='Operations')
        self.dept_b = Department.objects.create(name='Security')

        self.admin_user = User.objects.create_user(
            email='csv-admin@example.com',
            password=password,
            role=User.Role.SYSTEM_ADMIN,
            must_change_password=False,
        )
        self.hr_user = User.objects.create_user(
            email='csv-hr@example.com',
            password=password,
            role=User.Role.HR,
            must_change_password=False,
        )
        self.mgr_a = User.objects.create_user(
            email='csv-mgr-a@example.com',
            password=password,
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
        )
        self.mgr_b = User.objects.create_user(
            email='csv-mgr-b@example.com',
            password=password,
            role=User.Role.SHIFT_MANAGER,
            must_change_password=False,
        )
        self.flagged_hr = User.objects.create_user(
            email='csv-flagged@example.com',
            password=password,
            role=User.Role.HR,
            must_change_password=True,
        )

        self.emp_formula = Employee.objects.create(
            name='=SUM(1,2)',
            last_name='Kebede',
            department=self.dept_a,
        )
        self.emp_b = Employee.objects.create(
            name='Dawit',
            last_name='Tadesse',
            department=self.dept_b,
        )
        self.mgr_b.employee = self.emp_b
        self.mgr_b.save(update_fields=['employee'])

        self.shift_a = Shift.objects.create(
            name='Morning',
            department=self.dept_a,
            manager=self.mgr_a,
            start_time=time(8, 0),
            end_time=time(16, 0),
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
        )
        self.shift_b = Shift.objects.create(
            name='Night',
            department=self.dept_b,
            manager=self.mgr_b,
            start_time=time(22, 0),
            end_time=time(6, 0),
            working_days=[1, 2, 3, 4, 5],
            grace_period=10,
        )

        self.d1 = date(2027, 1, 4)
        self.d2 = date(2027, 1, 5)
        tz = ZoneInfo('Africa/Addis_Ababa')
        self.in_ts = datetime(2027, 1, 4, 7, 55, tzinfo=tz).astimezone(dt_timezone.utc)

        Leave.objects.create(
            employee=self.emp_formula,
            start_date=self.d1,
            end_date=self.d1,
            reason='Annual',
        )
        Record.objects.create(
            shift=self.shift_a,
            date=self.d1,
            employee=self.emp_formula,
            status=Record.Status.PRESENT,
            check_in_at=self.in_ts,
        )
        Record.objects.create(
            shift=self.shift_a,
            date=self.d2,
            employee=self.emp_formula,
            status=Record.Status.ABSENT,
        )
        Record.objects.create(
            shift=self.shift_b,
            date=self.d1,
            employee=self.emp_b,
            status=Record.Status.LATE,
            check_in_at=self.in_ts,
        )

        # Substitute mgr_b onto shift_a on d2 so mgr_a loses visibility on d2.
        ManagerSubstitution.objects.create(
            shift=self.shift_a,
            substitute=self.mgr_b,
            start_date=self.d2,
            end_date=self.d2,
            created_by=self.hr_user,
        )
        self.url = reverse('reports-attendance-csv')

    def _parse_csv(self, response) -> list[list[str]]:
        """Read a StreamingHttpResponse CSV body into parsed rows."""
        body = b''.join(response.streaming_content).decode('utf-8')
        return list(csv.reader(io.StringIO(body)))

    def test_permissions_and_filter_validation(self):
        """Deny anon (401), admin/flagged (403), and reject bad/missing/oversized date ranges."""
        params = {'start_date': self.d1.isoformat(), 'end_date': self.d2.isoformat()}
        self.client.credentials()
        self.assertEqual(self.client.get(self.url, params).status_code, status.HTTP_401_UNAUTHORIZED)

        for user in (self.admin_user, self.flagged_hr):
            self.client.force_authenticate(user=user)
            self.assertEqual(self.client.get(self.url, params).status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(user=self.hr_user)
        self.assertEqual(self.client.get(self.url).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.client.get(self.url, {'start_date': self.d2.isoformat(), 'end_date': self.d1.isoformat()}).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.get(self.url, {'start_date': '2026-01-01', 'end_date': '2027-01-03'}).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.get(self.url, {**params, 'department': 'not-a-uuid'}).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

    def test_hr_export_columns_org_timezone_flags_and_formula_escaping(self):
        """Stream header, ORG_TIME_ZONE timestamps, derived flags, and neutralize formula cells."""
        self.client.force_authenticate(user=self.hr_user)
        res = self.client.get(self.url, {'start_date': self.d1.isoformat(), 'end_date': self.d2.isoformat()})
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertTrue(res['Content-Type'].startswith('text/csv'))
        self.assertIn('attachment; filename="attendance_2027-01-04_2027-01-05.csv"', res['Content-Disposition'])

        rows = self._parse_csv(res)
        self.assertEqual(
            rows[0],
            [
                'date', 'department', 'shift', 'employee_name', 'employee_last_name',
                'status', 'check_in_at', 'check_out_at', 'is_incomplete',
                'on_leave_conflict', 'is_manager',
            ],
        )
        self.assertEqual(len(rows), 4)

        # Formula injection neutralized and derived flags accurate on row 1 (shift_a, d1).
        self.assertEqual(rows[1][3], "'=SUM(1,2)")
        self.assertTrue(rows[1][6].endswith('+03:00'))
        self.assertEqual(rows[1][8], 'true')   # is_incomplete
        self.assertEqual(rows[1][9], 'true')   # on_leave_conflict
        self.assertEqual(rows[1][10], 'false') # is_manager

        # Manager flag true on emp_b (row 2: shift_b, d1).
        self.assertEqual(rows[2][3], 'Dawit')
        self.assertEqual(rows[2][10], 'true')

        # Department filter narrows to Security only.
        dept_res = self.client.get(
            self.url,
            {'start_date': self.d1.isoformat(), 'end_date': self.d2.isoformat(), 'department': str(self.dept_b.id)},
        )
        dept_rows = self._parse_csv(dept_res)
        self.assertEqual(len(dept_rows), 2)
        self.assertEqual(dept_rows[1][1], 'Security')

    def test_manager_export_respects_substitutions(self):
        """Scope managers strictly to records they manage on record.date, including substitutions."""
        params = {'start_date': self.d1.isoformat(), 'end_date': self.d2.isoformat()}

        # mgr_a sees shift_a on d1 only (substituted out on d2).
        self.client.force_authenticate(user=self.mgr_a)
        res_a = self.client.get(self.url, params)
        rows_a = self._parse_csv(res_a)
        self.assertEqual(len(rows_a), 2)
        self.assertEqual(rows_a[1][0], self.d1.isoformat())
        self.assertEqual(rows_a[1][2], 'Morning')

        # mgr_b sees shift_b on d1 AND substituted shift_a on d2.
        self.client.force_authenticate(user=self.mgr_b)
        res_b = self.client.get(self.url, params)
        rows_b = self._parse_csv(res_b)
        self.assertEqual(len(rows_b), 3)
        self.assertEqual({(r[0], r[2]) for r in rows_b[1:]}, {(self.d1.isoformat(), 'Night'), (self.d2.isoformat(), 'Morning')})

        # Out-of-scope department yields header only.
        self.client.force_authenticate(user=self.mgr_a)
        empty_res = self.client.get(self.url, {**params, 'department': str(self.dept_b.id)})
        self.assertEqual(len(self._parse_csv(empty_res)), 1)
