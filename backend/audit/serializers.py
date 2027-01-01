"""Serializers for read-only audit history responses."""

from rest_framework import serializers

from .models import Audit


class AuditSerializer(serializers.ModelSerializer):
    """Serialize an Audit entry with nullable actor details for worker actions."""

    actor_id = serializers.UUIDField(read_only=True, allow_null=True)
    actor_email = serializers.EmailField(source='actor.email', read_only=True, allow_null=True)

    class Meta:
        model = Audit
        fields = [
            'id',
            'actor_id',
            'actor_email',
            'action',
            'date',
            'time',
            'entity_type',
            'entity_id',
            'old_value',
            'new_value',
            'reason',
        ]
        read_only_fields = fields
