"""Serializers for reading, creating, and updating employee leave records."""

from rest_framework import serializers

from accounts.models import Employee

from .models import Leave


class LeaveSerializer(serializers.ModelSerializer):
    """Read-only representation of an employee leave record."""

    employee_id = serializers.UUIDField(read_only=True)
    employee_name = serializers.SerializerMethodField()

    class Meta:
        model = Leave
        fields = ('id', 'employee_id', 'employee_name', 'start_date', 'end_date', 'reason')

    def get_employee_name(self, obj: Leave) -> str:
        """Return the employee's full name."""
        return f'{obj.employee.name} {obj.employee.last_name}'


class LeaveCreateSerializer(serializers.Serializer):
    """Validate payload for recording a new leave range."""

    employee_id = serializers.PrimaryKeyRelatedField(
        queryset=Employee.objects.all(),
        source='employee',
    )
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    reason = serializers.CharField(allow_blank=False, trim_whitespace=True)

    def validate(self, attrs):
        """Ensure end_date is not earlier than start_date."""
        if attrs['end_date'] < attrs['start_date']:
            raise serializers.ValidationError({'end_date': 'end_date cannot be before start_date.'})
        return attrs


class LeaveUpdateSerializer(serializers.Serializer):
    """Validate partial updates to an existing leave range."""

    start_date = serializers.DateField(required=False)
    end_date = serializers.DateField(required=False)
    reason = serializers.CharField(required=False, allow_blank=False, trim_whitespace=True)

    def validate(self, attrs):
        """Disallow editing employee_id or unknown fields and check end_date >= start_date."""
        disallowed = set(self.initial_data.keys()) - {'start_date', 'end_date', 'reason'}
        if disallowed:
            raise serializers.ValidationError(
                {field: 'This field cannot be edited on a leave record.' for field in sorted(disallowed)}
            )

        leave = self.context['leave']
        new_start = attrs.get('start_date', leave.start_date)
        new_end = attrs.get('end_date', leave.end_date)
        if new_end < new_start:
            raise serializers.ValidationError({'end_date': 'end_date cannot be before start_date.'})
        return attrs
