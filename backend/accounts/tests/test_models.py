from django.contrib.auth import authenticate, get_user_model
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
