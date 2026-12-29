"""Serializers for shifts, employee shift assignments, and manager substitutions."""

from rest_framework import serializers

from accounts.models import Department, Employee, User

from .models import ManagerSubstitution, Shift, ShiftAssignment
from .services import org_today, validate_shift_timing


class ShiftSerializer(serializers.ModelSerializer):
    """Read-only representation of a shift."""

    department_id = serializers.UUIDField(read_only=True)
    department_name = serializers.CharField(source='department.name', read_only=True)
    manager_id = serializers.UUIDField(read_only=True)
    is_night_shift = serializers.BooleanField(read_only=True)

    class Meta:
        model = Shift
        fields = (
            'id',
            'name',
            'department_id',
            'department_name',
            'manager_id',
            'start_time',
            'end_time',
            'is_night_shift',
            'working_days',
            'grace_period',
            'check_in_opens_before',
            'check_out_opens_after',
            'session_duration',
        )


class ShiftWriteSerializer(serializers.ModelSerializer):
    """Validate payload for creating or updating a shift."""

    department_id = serializers.PrimaryKeyRelatedField(
        queryset=Department.objects.all(),
        source='department',
    )
    manager_id = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.all(),
        source='manager',
    )
    check_in_opens_before = serializers.IntegerField(default=15)
    check_out_opens_after = serializers.IntegerField(default=0)
    session_duration = serializers.IntegerField(default=30)

    class Meta:
        model = Shift
        fields = (
            'name',
            'department_id',
            'manager_id',
            'start_time',
            'end_time',
            'working_days',
            'grace_period',
            'check_in_opens_before',
            'check_out_opens_after',
            'session_duration',
        )

    def validate_name(self, value: str) -> str:
        """Strip whitespace and reject blank shift names."""
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError('Shift name cannot be blank.')
        return cleaned

    def validate_manager_id(self, manager: User) -> User:
        """Require manager to be an active user with the shift_manager role."""
        if manager.role != User.Role.SHIFT_MANAGER:
            raise serializers.ValidationError('Manager must have the shift_manager role.')
        if manager.archived_at is not None:
            raise serializers.ValidationError('Manager account must be active (not archived).')
        return manager

    def validate(self, attrs):
        """Enforce unique name per department (case-insensitive) and timing rules."""
        instance = self.instance
        name = attrs.get('name', instance.name if instance else '')
        department = attrs.get('department', instance.department if instance else None)
        start_time = attrs.get('start_time', instance.start_time if instance else None)
        end_time = attrs.get('end_time', instance.end_time if instance else None)
        working_days = attrs.get('working_days', instance.working_days if instance else None)
        grace_period = attrs.get('grace_period', instance.grace_period if instance else None)
        check_in_opens_before = attrs.get(
            'check_in_opens_before',
            instance.check_in_opens_before if instance else 15,
        )
        check_out_opens_after = attrs.get(
            'check_out_opens_after',
            instance.check_out_opens_after if instance else 0,
        )
        session_duration = attrs.get(
            'session_duration',
            instance.session_duration if instance else 30,
        )

        if department is not None and name:
            dup_qs = Shift.objects.filter(department=department, name__iexact=name)
            if instance is not None:
                dup_qs = dup_qs.exclude(pk=instance.pk)
            if dup_qs.exists():
                raise serializers.ValidationError(
                    {'name': 'A shift with this name already exists in this department.'}
                )

        if not isinstance(working_days, list):
            raise serializers.ValidationError(
                {'working_days': 'working_days must be a list of ISO weekday numbers.'}
            )

        validate_shift_timing(
            start_time=start_time,
            end_time=end_time,
            working_days=working_days,
            grace_period=grace_period,
            check_in_opens_before=check_in_opens_before,
            check_out_opens_after=check_out_opens_after,
            session_duration=session_duration,
        )
        return attrs


class ShiftSessionSettingsSerializer(serializers.Serializer):
    """Validate partial updates to a shift's session timing settings."""

    check_in_opens_before = serializers.IntegerField(required=False)
    check_out_opens_after = serializers.IntegerField(required=False)
    session_duration = serializers.IntegerField(required=False)
    grace_period = serializers.IntegerField(required=False)

    def validate(self, attrs):
        """Merge incoming settings with the shift and enforce timing invariants."""
        shift = self.context['shift']
        validate_shift_timing(
            start_time=shift.start_time,
            end_time=shift.end_time,
            working_days=shift.working_days,
            grace_period=attrs.get('grace_period', shift.grace_period),
            check_in_opens_before=attrs.get('check_in_opens_before', shift.check_in_opens_before),
            check_out_opens_after=attrs.get('check_out_opens_after', shift.check_out_opens_after),
            session_duration=attrs.get('session_duration', shift.session_duration),
        )
        return attrs


class ShiftAssignmentSerializer(serializers.ModelSerializer):
    """Read-only representation of an employee shift assignment."""

    employee_id = serializers.UUIDField(read_only=True)
    shift_id = serializers.UUIDField(read_only=True)
    shift_name = serializers.CharField(source='shift.name', read_only=True)

    class Meta:
        model = ShiftAssignment
        fields = ('id', 'employee_id', 'shift_id', 'shift_name', 'start_date', 'end_date')


class ShiftAssignmentCreateSerializer(serializers.Serializer):
    """Validate payload for creating or reassigning a shift assignment."""

    shift_id = serializers.PrimaryKeyRelatedField(queryset=Shift.objects.all(), source='shift')
    start_date = serializers.DateField()
    end_date = serializers.DateField(required=False, allow_null=True)

    def validate(self, attrs):
        """Ensure end_date is not before start_date when provided."""
        end_date = attrs.get('end_date')
        if end_date is not None and end_date < attrs['start_date']:
            raise serializers.ValidationError({'end_date': 'end_date cannot be before start_date.'})
        return attrs


class ShiftAssignmentUpdateSerializer(serializers.Serializer):
    """Validate updating end_date on an existing shift assignment."""

    end_date = serializers.DateField(allow_null=True)

    def validate(self, attrs):
        """Reject edits to fields other than end_date and enforce start_date/today bounds."""
        disallowed = set(self.initial_data.keys()) - {'end_date'}
        if disallowed:
            raise serializers.ValidationError(
                {field: 'Only end_date can be edited on a shift assignment.' for field in sorted(disallowed)}
            )
        assignment = self.context['assignment']
        end_date = attrs['end_date']
        if end_date is not None:
            if end_date < assignment.start_date:
                raise serializers.ValidationError({'end_date': 'end_date cannot be before start_date.'})
            if end_date < org_today():
                raise serializers.ValidationError({'end_date': 'end_date cannot be earlier than today.'})
        return attrs


class ManagerSubstitutionSerializer(serializers.ModelSerializer):
    """Read-only representation of a manager substitution."""

    shift_id = serializers.UUIDField(read_only=True)
    substitute_id = serializers.UUIDField(read_only=True)
    substitute_email = serializers.EmailField(source='substitute.email', read_only=True)
    created_by_id = serializers.UUIDField(read_only=True)

    class Meta:
        model = ManagerSubstitution
        fields = (
            'id',
            'shift_id',
            'substitute_id',
            'substitute_email',
            'start_date',
            'end_date',
            'created_by_id',
        )


class ManagerSubstitutionCreateSerializer(serializers.Serializer):
    """Validate payload for creating a manager substitution."""

    substitute_id = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.all(),
        source='substitute',
    )
    start_date = serializers.DateField()
    end_date = serializers.DateField()

    def validate(self, attrs):
        """Enforce today-or-later start_date and end_date >= start_date."""
        today = self.context.get('today') or org_today()
        start_date = attrs['start_date']
        end_date = attrs['end_date']
        if start_date < today:
            raise serializers.ValidationError({'start_date': 'start_date cannot be in the past.'})
        if end_date < start_date:
            raise serializers.ValidationError({'end_date': 'end_date cannot be before start_date.'})
        return attrs


class ManagerSubstitutionUpdateSerializer(serializers.Serializer):
    """Validate partial updates to a manager substitution."""

    substitute_id = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.all(),
        source='substitute',
        required=False,
    )
    start_date = serializers.DateField(required=False)
    end_date = serializers.DateField(required=False)

    def validate(self, attrs):
        """Enforce allowed fields and date bounds for upcoming vs ongoing substitutions."""
        disallowed = set(self.initial_data.keys()) - {'substitute_id', 'start_date', 'end_date'}
        if disallowed:
            raise serializers.ValidationError(
                {field: 'This field cannot be edited on a substitution.' for field in sorted(disallowed)}
            )

        substitution = self.context['substitution']
        today = self.context.get('today') or org_today()
        is_ongoing = substitution.start_date <= today

        new_start = attrs.get('start_date', substitution.start_date)
        new_end = attrs.get('end_date', substitution.end_date)
        new_substitute = attrs.get('substitute', substitution.substitute)

        if is_ongoing:
            errors = {}
            if new_start != substitution.start_date:
                errors['start_date'] = 'start_date cannot be changed once a substitution has started.'
            if new_substitute.pk != substitution.substitute_id:
                errors['substitute_id'] = 'substitute_id cannot be changed once a substitution has started.'
            if new_end < today:
                errors['end_date'] = 'end_date cannot be earlier than today.'
            if errors:
                raise serializers.ValidationError(errors)
        else:
            if new_start < today:
                raise serializers.ValidationError({'start_date': 'start_date cannot be in the past.'})

        if new_end < new_start:
            raise serializers.ValidationError({'end_date': 'end_date cannot be before start_date.'})

        return attrs
