"""Serializers for sessions, manual entries, attendance events, and records."""

from rest_framework import serializers

from .models import AttendanceEvent, Record, Session


class AttendanceEventSerializer(serializers.ModelSerializer):
    """Read-only representation of an append-only attendance event."""

    session_id = serializers.UUIDField(read_only=True)
    employee_id = serializers.UUIDField(read_only=True)
    employee_name = serializers.SerializerMethodField()
    created_by_id = serializers.UUIDField(read_only=True)

    class Meta:
        model = AttendanceEvent
        fields = (
            'id',
            'session_id',
            'employee_id',
            'employee_name',
            'type',
            'method',
            'device_id',
            'created_by_id',
            'occurred_at',
            'received_at',
            'reason',
        )

    def get_employee_name(self, obj: AttendanceEvent) -> str:
        """Return the employee's full name."""
        return f'{obj.employee.name} {obj.employee.last_name}'


class RecordSerializer(serializers.ModelSerializer):
    """Read-only representation of a daily attendance record with derived flags."""

    shift_id = serializers.UUIDField(read_only=True)
    shift_name = serializers.CharField(source='shift.name', read_only=True)
    employee_id = serializers.UUIDField(read_only=True)
    employee_name = serializers.SerializerMethodField()
    is_incomplete = serializers.BooleanField(read_only=True)
    on_leave_conflict = serializers.SerializerMethodField()
    is_manager = serializers.SerializerMethodField()

    class Meta:
        model = Record
        fields = (
            'id',
            'shift_id',
            'shift_name',
            'date',
            'employee_id',
            'employee_name',
            'status',
            'check_in_at',
            'check_out_at',
            'is_incomplete',
            'on_leave_conflict',
            'is_manager',
        )

    def get_employee_name(self, obj: Record) -> str:
        """Return the employee's full name."""
        return f'{obj.employee.name} {obj.employee.last_name}'

    def get_on_leave_conflict(self, obj: Record) -> bool:
        """Return True when status is present/late while a leave covers record.date."""
        has_leave = getattr(obj, 'has_leave', False)
        return bool(has_leave) and obj.status in (Record.Status.PRESENT, Record.Status.LATE)

    def get_is_manager(self, obj: Record) -> bool:
        """Return True when the employee is linked to a shift_manager user account."""
        return bool(getattr(obj, 'is_manager_flag', False))


class SessionSerializer(serializers.ModelSerializer):
    """Read-only representation of a session."""

    shift_id = serializers.UUIDField(read_only=True)
    shift_name = serializers.CharField(source='shift.name', read_only=True)
    approved_by_id = serializers.UUIDField(read_only=True)
    is_missed = serializers.BooleanField(read_only=True)

    class Meta:
        model = Session
        fields = (
            'id',
            'shift_id',
            'shift_name',
            'date',
            'type',
            'opening_time',
            'close_time',
            'opened_at',
            'closed_at',
            'pending_review_at',
            'approved_by_id',
            'approved_at',
            'status',
            'is_missed',
        )


class SessionCreateSerializer(serializers.Serializer):
    """Validate payload for manually creating a missing session."""

    shift_id = serializers.UUIDField()
    date = serializers.DateField()
    type = serializers.ChoiceField(choices=Session.Type.choices)
    opening_time = serializers.DateTimeField(required=False)
    close_time = serializers.DateTimeField(required=False)

    def validate(self, attrs):
        """Require close_time > opening_time when both are supplied explicitly."""
        opening_time = attrs.get('opening_time')
        close_time = attrs.get('close_time')
        if opening_time is not None and close_time is not None and close_time <= opening_time:
            raise serializers.ValidationError({'close_time': 'close_time must be after opening_time.'})
        return attrs


class SessionUpdateSerializer(serializers.Serializer):
    """Validate editing planned times on a scheduled or open session."""

    opening_time = serializers.DateTimeField(required=False)
    close_time = serializers.DateTimeField(required=False)

    def validate(self, attrs):
        """Disallow unknown fields and enforce status-dependent time rules."""
        disallowed = set(self.initial_data.keys()) - {'opening_time', 'close_time'}
        if disallowed:
            raise serializers.ValidationError(
                {field: 'Only opening_time and close_time may be edited.' for field in sorted(disallowed)}
            )
        if not attrs:
            raise serializers.ValidationError('Provide opening_time and/or close_time to update.')

        session = self.context['session']
        now = self.context['now']

        if session.status == Session.Status.OPEN and 'opening_time' in attrs:
            raise serializers.ValidationError(
                {'opening_time': 'opening_time cannot be edited while a session is open.'}
            )

        new_open = attrs.get('opening_time', session.opening_time)
        new_close = attrs.get('close_time', session.close_time)
        if 'opening_time' in attrs and new_open < now:
            raise serializers.ValidationError({'opening_time': 'New opening_time cannot be in the past.'})
        if 'close_time' in attrs and new_close < now:
            raise serializers.ValidationError(
                {'close_time': 'New close_time cannot be in the past; use /close/ to close now.'}
            )
        if new_close <= new_open:
            raise serializers.ValidationError({'close_time': 'close_time must be after opening_time.'})
        return attrs


class ManualEntrySerializer(serializers.Serializer):
    """Validate payload for adding a manual attendance entry to a session."""

    employee_id = serializers.UUIDField()
    occurred_at = serializers.DateTimeField()
    reason = serializers.CharField(allow_blank=False, trim_whitespace=True)


class RecordCorrectionSerializer(serializers.Serializer):
    """Validate HR corrections to a daily attendance record."""

    status = serializers.ChoiceField(choices=Record.Status.choices, required=False)
    check_in_at = serializers.DateTimeField(required=False, allow_null=True)
    check_out_at = serializers.DateTimeField(required=False, allow_null=True)
    reason = serializers.CharField(allow_blank=False, trim_whitespace=True)

    def validate(self, attrs):
        """Disallow unknown fields and enforce check_out_at > check_in_at when both set."""
        disallowed = set(self.initial_data.keys()) - {'status', 'check_in_at', 'check_out_at', 'reason'}
        if disallowed:
            raise serializers.ValidationError(
                {field: 'This field cannot be edited on a record.' for field in sorted(disallowed)}
            )

        record = self.context['record']
        new_in = attrs['check_in_at'] if 'check_in_at' in attrs else record.check_in_at
        new_out = attrs['check_out_at'] if 'check_out_at' in attrs else record.check_out_at
        if new_in is not None and new_out is not None and new_out <= new_in:
            raise serializers.ValidationError({'check_out_at': 'check_out_at must be after check_in_at.'})
        return attrs
