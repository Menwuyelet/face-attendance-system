"""DRF authentication class for capture devices using 'Authorization: Device <key>'."""

from django.contrib.auth.models import AnonymousUser
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed

from .models import Device, hash_device_key


class DeviceAuthentication(BaseAuthentication):
    """Authenticate a capture device via 'Authorization: Device <key>'.

    Leaves request.user as AnonymousUser so a device key is never treated as a
    human user, and places the active Device instance in request.auth.
    """

    keyword = 'Device'

    def authenticate_header(self, request) -> str:
        """Return the challenge header so invalid or missing device auth yields 401."""
        return self.keyword

    def authenticate(self, request):
        """Validate the device key header, returning (AnonymousUser, device) or None."""
        auth_header = request.META.get('HTTP_AUTHORIZATION', '')
        if not auth_header:
            return None

        parts = auth_header.split(' ')
        if parts[0] != self.keyword:
            return None

        if len(parts) != 2 or not parts[1].strip():
            raise AuthenticationFailed('Invalid device authorization header.')

        raw_key = parts[1].strip()
        key_hash = hash_device_key(raw_key)
        device = Device.objects.select_related('department').filter(key_hash=key_hash).first()
        if device is None or not device.active or device.revoked_at is not None:
            raise AuthenticationFailed('Unknown or revoked device key.')

        return (AnonymousUser(), device)
