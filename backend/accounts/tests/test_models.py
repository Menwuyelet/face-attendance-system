from django.contrib.auth import authenticate, get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

User = get_user_model()


class ArchivedUserLoginTest(TestCase):
    def test_archived_user_cannot_authenticate(self):
        email = 'manager@example.com'
        password = 'correct-horse-battery-staple'
        user = User.objects.create_user(
            email=email,
            password=password,
            role=User.Role.SHIFT_MANAGER,
        )

        self.assertEqual(authenticate(email=email, password=password), user)

        user.archived_at = timezone.now()
        user.save(update_fields=['archived_at'])

        self.assertFalse(user.is_active)
        self.assertIsNone(authenticate(email=email, password=password))


class UserConstraintsAndAuthTest(TestCase):
    def test_login_with_mixed_case_email(self):
        password = 'correct-horse-battery-staple'
        user = User.objects.create_user(
            email='  Manager@Example.COM ',
            password=password,
            role=User.Role.SHIFT_MANAGER,
        )

        self.assertEqual(user.email, 'manager@example.com')
        self.assertEqual(authenticate(email='  MaNaGeR@eXaMpLe.CoM  ', password=password), user)

    def test_case_variant_duplicate_email_is_rejected(self):
        User.objects.create_user(
            email='hr@example.com',
            password='correct-horse-battery-staple',
            role=User.Role.HR,
        )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                # bulk_create bypasses User.save() to verify the DB-level functional constraint.
                User.objects.bulk_create([
                    User(email='HR@EXAMPLE.COM', password='x', role=User.Role.HR),
                ])

    def test_invalid_role_is_rejected(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                User(email='bad@example.com', password='x', role='invalid_role').save()

    def test_create_superuser_gets_system_admin_role(self):
        superuser = User.objects.create_superuser(
            email='Admin@Example.com',
            password='correct-horse-battery-staple',
        )

        self.assertEqual(superuser.role, User.Role.SYSTEM_ADMIN)
        self.assertEqual(superuser.email, 'admin@example.com')
        self.assertTrue(superuser.is_staff)
        self.assertTrue(superuser.is_superuser)
