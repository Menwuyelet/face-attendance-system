"""Role permission helper for shift managers."""

from rest_framework.permissions import BasePermission

from accounts.models import User


class IsShiftManager(BasePermission):
    """Allow access only to authenticated users with the shift_manager role."""

    def has_permission(self, request, view) -> bool:
        """Check authentication and exact SHIFT_MANAGER role match."""
        user = request.user
        return bool(user and user.is_authenticated and user.role == User.Role.SHIFT_MANAGER)
