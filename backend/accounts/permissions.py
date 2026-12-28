from rest_framework.permissions import BasePermission


class PasswordChangeNotRequired(BasePermission):
    """Deny authenticated users who still must change their password."""

    message = 'Password change required before accessing this resource.'

    def has_permission(self, request, view) -> bool:
        user = request.user
        if not user or not user.is_authenticated:
            return True
        return not user.must_change_password
