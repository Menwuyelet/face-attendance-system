"""Serializers for listing and registering capture devices."""

from rest_framework import serializers

from accounts.models import Department

from .models import Device


class DeviceSerializer(serializers.ModelSerializer):
    """Read-only representation of a capture device (never exposes key_hash)."""

    department_id = serializers.UUIDField(read_only=True)
    department_name = serializers.CharField(source='department.name', read_only=True)

    class Meta:
        model = Device
        fields = ('id', 'name', 'department_id', 'department_name', 'active', 'revoked_at')


class DeviceCreateSerializer(serializers.Serializer):
    """Validate payload for registering a new capture device."""

    name = serializers.CharField(max_length=150, allow_blank=False, trim_whitespace=True)
    department_id = serializers.PrimaryKeyRelatedField(
        queryset=Department.objects.all(),
        source='department',
    )
