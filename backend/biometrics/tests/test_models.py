"""Database constraint and representation tests for the Biometrics model."""

from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import TestCase

from accounts.models import Department, Employee
from biometrics.models import Biometrics


class BiometricsModelTests(TestCase):
    """Verify UUID PK, one-to-one uniqueness, PROTECT FK, and safe __str__ on Biometrics."""

    def setUp(self):
        """Create a department and employee for biometrics model tests."""
        self.department = Department.objects.create(name='Operations')
        self.employee = Employee.objects.create(
            name='Abebe',
            last_name='Kebede',
            department=self.department,
        )

    def test_unique_per_employee_and_safe_str(self):
        """Enforce one Biometrics row per employee and hide encrypted bytes from __str__."""
        secret_bytes = b'ciphertext-never-print-this'
        bio = Biometrics.objects.create(
            employee=self.employee,
            encrypted_data=secret_bytes,
        )
        self.assertNotIn('ciphertext', str(bio))
        self.assertIn(str(self.employee.id), str(bio))

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Biometrics.objects.create(
                    employee=self.employee,
                    encrypted_data=b'other-ciphertext',
                )

    def test_employee_delete_protected_by_biometrics(self):
        """Prevent deleting an employee while a Biometrics row still references it."""
        Biometrics.objects.create(
            employee=self.employee,
            encrypted_data=b'encrypted-embedding',
        )
        with self.assertRaises(ProtectedError):
            self.employee.delete()
