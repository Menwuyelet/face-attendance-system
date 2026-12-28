"""DRF permission classes for account security and role-based access."""

from rest_framework.permissions import BasePermission

from .models import User


class PasswordChangeNotRequired(BasePermission):
    """Deny authenticated users who still must change their password."""

    message = 'Password change required before accessing this resource.'

    def has_permission(self, request, view) -> bool:
        user = request.user
        if not user or not user.is_authenticated:
            return True
        return not user.must_change_password


class IsSystemAdmin(BasePermission):
    """Allow access only to authenticated users with the system_admin role."""

    def has_permission(self, request, view) -> bool:
        """Check authentication and exact SYSTEM_ADMIN role match."""
        user = request.user
        return bool(user and user.is_authenticated and user.role == User.Role.SYSTEM_ADMIN)


class IsHR(BasePermission):
    """Allow access only to authenticated users with the hr role."""

    def has_permission(self, request, view) -> bool:
        """Check authentication and exact HR role match."""
        user = request.user
        return bool(user and user.is_authenticated and user.role == User.Role.HR)
