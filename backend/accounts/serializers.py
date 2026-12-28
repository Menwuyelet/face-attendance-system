from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer, TokenRefreshSerializer
from rest_framework_simplejwt.tokens import RefreshToken

from .models import Department, Employee

User = get_user_model()


class EmployeeSummarySerializer(serializers.ModelSerializer):
    department_id = serializers.UUIDField(read_only=True)
    department_name = serializers.CharField(source='department.name', read_only=True)

    class Meta:
        model = Employee
        fields = ('id', 'name', 'last_name', 'department_id', 'department_name')


class LoginSerializer(TokenObtainPairSerializer):
    def validate(self, attrs):
        username_field = self.username_field
        if username_field in attrs and isinstance(attrs[username_field], str):
            attrs[username_field] = attrs[username_field].strip().lower()

        data = super().validate(attrs)
        user_payload = {
            'id': str(self.user.id),
            'email': self.user.email,
            'role': self.user.role,
            'must_change_password': self.user.must_change_password,
        }
        if self.user.employee_id is not None:
            user_payload['employee_id'] = str(self.user.employee_id)

        data['user'] = user_payload
        return data


class ActiveUserTokenRefreshSerializer(TokenRefreshSerializer):
    def validate(self, attrs):
        try:
            refresh = RefreshToken(attrs['refresh'])
        except TokenError as exc:
            raise InvalidToken(exc.args[0]) from exc

        user_id = refresh.get('user_id')
        user = User.objects.filter(id=user_id).first()
        if user is None or not user.is_active:
            raise AuthenticationFailed('No active account found for the given token.')

        return super().validate(attrs)


class LogoutSerializer(serializers.Serializer):
    refresh = serializers.CharField()


class ChangePasswordSerializer(serializers.Serializer):
    old_password = serializers.CharField(write_only=True)
    new_password = serializers.CharField(write_only=True)

    def validate_old_password(self, value: str) -> str:
        user = self.context['request'].user
        if not user.check_password(value):
            raise serializers.ValidationError('Current password is incorrect.')
        return value

    def validate(self, attrs):
        user = self.context['request'].user
        if attrs['new_password'] == attrs['old_password']:
            raise serializers.ValidationError(
                {'new_password': 'New password must be different from the current password.'}
            )
        try:
            validate_password(attrs['new_password'], user=user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({'new_password': list(exc.messages)}) from exc
        return attrs


class MeSerializer(serializers.ModelSerializer):
    employee = EmployeeSummarySerializer(read_only=True, allow_null=True)

    class Meta:
        model = User
        fields = ('id', 'email', 'role', 'must_change_password', 'employee')


class UserSerializer(serializers.ModelSerializer):
    """Read-only representation of a user account without credentials."""

    employee_id = serializers.UUIDField(read_only=True, allow_null=True)

    class Meta:
        model = User
        fields = ('id', 'email', 'role', 'employee_id', 'archived_at', 'must_change_password')


class UserCreateSerializer(serializers.Serializer):
    """Validate payload for admin-initiated user creation."""

    email = serializers.EmailField()
    role = serializers.ChoiceField(choices=User.Role.choices)
    employee_id = serializers.PrimaryKeyRelatedField(
        queryset=Employee.objects.all(),
        required=False,
        allow_null=True,
        source='employee',
    )

    def validate_email(self, value: str) -> str:
        """Normalize email and reject case-variant duplicates."""
        normalized = value.strip().lower()
        if User.objects.filter(email=normalized).exists():
            raise serializers.ValidationError('A user with this email already exists.')
        return normalized

    def validate_employee_id(self, employee: Employee | None) -> Employee | None:
        """Ensure a linked employee is active and not already linked to another user."""
        if employee is None:
            return None
        if employee.deactivated_at is not None:
            raise serializers.ValidationError('Cannot link a user to a deactivated employee.')
        if User.objects.filter(employee=employee).exists():
            raise serializers.ValidationError('This employee is already linked to a user.')
        return employee


class DepartmentSerializer(serializers.ModelSerializer):
    """Serialize and validate Department creation and renaming."""

    class Meta:
        model = Department
        fields = ('id', 'name')

    def validate_name(self, value: str) -> str:
        """Strip whitespace and enforce case-insensitive department name uniqueness."""
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError('Department name cannot be blank.')
        qs = Department.objects.filter(name__iexact=cleaned)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError('A department with this name already exists.')
        return cleaned


class EmployeeAdminSerializer(serializers.ModelSerializer):
    """Restricted employee representation for system_admin (id, names, department only)."""

    department_id = serializers.UUIDField(read_only=True)
    department_name = serializers.CharField(source='department.name', read_only=True)

    class Meta:
        model = Employee
        fields = ('id', 'name', 'last_name', 'department_id', 'department_name')


class EmployeeSerializer(serializers.ModelSerializer):
    """Full employee representation for HR."""

    department_id = serializers.UUIDField(read_only=True)
    department_name = serializers.CharField(source='department.name', read_only=True)

    class Meta:
        model = Employee
        fields = (
            'id',
            'name',
            'last_name',
            'department_id',
            'department_name',
            'consent_date',
            'deactivated_at',
        )


class EmployeeWriteSerializer(serializers.ModelSerializer):
    """Validate payload for HR creating or updating an employee."""

    department_id = serializers.PrimaryKeyRelatedField(
        queryset=Department.objects.all(),
        source='department',
    )

    class Meta:
        model = Employee
        fields = ('name', 'last_name', 'department_id')

    def validate_name(self, value: str) -> str:
        """Strip whitespace and reject blank first names."""
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError('Name cannot be blank.')
        return cleaned

    def validate_last_name(self, value: str) -> str:
        """Strip whitespace and reject blank last names."""
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError('Last name cannot be blank.')
        return cleaned
