"""DRF permission class for device-only API endpoints."""

from rest_framework.permissions import BasePermission

from .models import Device


class IsAuthenticatedDevice(BasePermission):
    """Allow access only when request.auth is an active, unrevoked Device."""

    def has_permission(self, request, view) -> bool:
        """Check that request.auth holds an active Device instance."""
        device = request.auth
        return (
            isinstance(device, Device)
            and device.active
            and device.revoked_at is None
        )
