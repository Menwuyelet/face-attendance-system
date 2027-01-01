import secrets
import uuid

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from audit.services import log_audit
from biometrics.models import Biometrics
from core.pagination import StandardPageNumberPagination
from shifts.models import Shift, ShiftAssignment
from shifts.permissions import IsShiftManager
from shifts.services import (
    active_or_future_assignments,
    active_or_future_substitutions,
    managed_shifts_for,
    org_today,
)

from .models import Department, Employee, User
from .permissions import IsHR, IsSystemAdmin, PasswordChangeNotRequired
from .serializers import (
    ActiveUserTokenRefreshSerializer,
    ChangePasswordSerializer,
    DepartmentSerializer,
    EmployeeAdminSerializer,
    EmployeeSerializer,
    EmployeeWriteSerializer,
    LoginSerializer,
    LogoutSerializer,
    MeSerializer,
    UserCreateSerializer,
    UserSerializer,
)


def _revoke_all_refresh_tokens(user: User) -> None:
    """Blacklist all outstanding Simple JWT refresh tokens belonging to user."""
    existing_token_ids = list(
        OutstandingToken.objects.filter(user=user).values_list('id', flat=True)
    )
    BlacklistedToken.objects.bulk_create(
        [BlacklistedToken(token_id=token_id) for token_id in existing_token_ids],
        ignore_conflicts=True,
    )


def _generate_one_time_password() -> str:
    """Generate a high-entropy random one-time password."""
    return secrets.token_urlsafe(18)


class LoginRateThrottle(AnonRateThrottle):
    scope = 'login'


class LoginView(TokenObtainPairView):
    permission_classes = [AllowAny]
    throttle_classes = [LoginRateThrottle]
    serializer_class = LoginSerializer


class RefreshView(TokenRefreshView):
    permission_classes = [AllowAny]
    serializer_class = ActiveUserTokenRefreshSerializer


class LogoutView(APIView):
    # Explicitly allowed even when must_change_password=True so users can sign out.
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = LogoutSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            token = RefreshToken(serializer.validated_data['refresh'])
        except TokenError as exc:
            raise ValidationError({'refresh': 'Invalid or expired refresh token.'}) from exc

        if str(token.get('user_id')) != str(request.user.id):
            raise PermissionDenied('You cannot revoke another user\'s refresh token.')

        try:
            token.blacklist()
        except TokenError as exc:
            raise ValidationError({'refresh': 'Refresh token is already blacklisted.'}) from exc

        return Response({'detail': 'Logged out.'}, status=status.HTTP_200_OK)


class ChangePasswordView(APIView):
    # Explicitly allowed when must_change_password=True so users can clear the flag.
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = ChangePasswordSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)

        user = request.user
        with transaction.atomic():
            user.set_password(serializer.validated_data['new_password'])
            user.must_change_password = False
            user.save(update_fields=['password', 'must_change_password'])

            _revoke_all_refresh_tokens(user)

            new_refresh = RefreshToken.for_user(user)

        return Response(
            {
                'detail': 'Password changed.',
                'access': str(new_refresh.access_token),
                'refresh': str(new_refresh),
            },
            status=status.HTTP_200_OK,
        )


class MeView(APIView):
    def get(self, request):
        user = User.objects.select_related('employee__department').get(pk=request.user.pk)
        return Response(MeSerializer(user).data, status=status.HTTP_200_OK)


class UserListCreateView(APIView):
    """Admin-only endpoint to list users or create one with a one-time password."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, IsSystemAdmin]

    def get(self, request):
        """List all user accounts without credentials (paginated)."""
        users = User.objects.all()
        paginator = StandardPageNumberPagination()
        page = paginator.paginate_queryset(users, request, view=self)
        return paginator.get_paginated_response(UserSerializer(page, many=True).data)

    def post(self, request):
        """Create a user with a random one-time password and record an audit entry."""
        serializer = UserCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        one_time_password = _generate_one_time_password()
        with transaction.atomic():
            user = User.objects.create_user(
                email=serializer.validated_data['email'],
                password=one_time_password,
                role=serializer.validated_data['role'],
                employee=serializer.validated_data.get('employee'),
                must_change_password=True,
            )
            log_audit(
                actor=request.user,
                action='user.created',
                entity_type='user',
                entity_id=user.id,
                old_value=None,
                new_value={
                    'email': user.email,
                    'role': user.role,
                    'employee_id': str(user.employee_id) if user.employee_id else None,
                    'must_change_password': user.must_change_password,
                },
            )

        data = UserSerializer(user).data
        data['one_time_password'] = one_time_password
        return Response(data, status=status.HTTP_201_CREATED)


class UserArchiveView(APIView):
    """Admin-only endpoint to archive a user account and revoke its tokens."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, IsSystemAdmin]

    def post(self, request, pk):
        """Archive the target user after locking and checking managed shifts/substitutions."""
        today = org_today()
        with transaction.atomic():
            # Lock user row before checking archived status, managed shifts, or substitutions.
            user = get_object_or_404(User.objects.select_for_update(), pk=pk)
            if user.pk == request.user.pk:
                raise PermissionDenied('You cannot archive your own account.')
            if user.archived_at is not None:
                return Response(
                    {'detail': 'User is already archived.'},
                    status=status.HTTP_409_CONFLICT,
                )
            if Shift.objects.filter(manager=user).exists():
                return Response(
                    {'detail': 'Cannot archive a user who manages a shift.'},
                    status=status.HTTP_409_CONFLICT,
                )
            if active_or_future_substitutions(user, today).exists():
                return Response(
                    {'detail': 'Cannot archive a user with a current or future substitution.'},
                    status=status.HTTP_409_CONFLICT,
                )

            user.archived_at = timezone.now()
            user.save(update_fields=['archived_at'])
            _revoke_all_refresh_tokens(user)
            log_audit(
                actor=request.user,
                action='user.archived',
                entity_type='user',
                entity_id=user.id,
                old_value={'archived_at': None},
                new_value={'archived_at': user.archived_at.isoformat()},
            )

        return Response(UserSerializer(user).data, status=status.HTTP_200_OK)


class UserUnarchiveView(APIView):
    """Admin-only endpoint to restore an archived user account."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, IsSystemAdmin]

    def post(self, request, pk):
        """Clear archived_at on an archived user unless their employee is deactivated."""
        peek = get_object_or_404(User.objects.only('id', 'employee_id'), pk=pk)
        with transaction.atomic():
            # Lock order: employee (when linked) -> user, matching EmployeeDeactivateView.
            employee = (
                get_object_or_404(Employee.objects.select_for_update(), pk=peek.employee_id)
                if peek.employee_id is not None
                else None
            )
            user = get_object_or_404(User.objects.select_for_update(), pk=pk)
            if user.archived_at is None:
                return Response(
                    {'detail': 'User is not archived.'},
                    status=status.HTTP_409_CONFLICT,
                )
            if user.employee_id is not None and (employee is None or employee.deactivated_at is not None):
                return Response(
                    {'detail': 'Cannot unarchive a user whose employee is deactivated.'},
                    status=status.HTTP_409_CONFLICT,
                )

            previous_archived_at = user.archived_at
            user.archived_at = None
            user.save(update_fields=['archived_at'])
            log_audit(
                actor=request.user,
                action='user.unarchived',
                entity_type='user',
                entity_id=user.id,
                old_value={'archived_at': previous_archived_at.isoformat()},
                new_value={'archived_at': None},
            )

        return Response(UserSerializer(user).data, status=status.HTTP_200_OK)


class UserResetPasswordView(APIView):
    """Admin-only endpoint to issue a one-time password and revoke all tokens."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, IsSystemAdmin]

    def post(self, request, pk):
        """Reset an active user's password to a random one-time password and audit it."""
        user = get_object_or_404(User, pk=pk)
        if user.archived_at is not None:
            return Response(
                {'detail': 'Cannot reset password for an archived user.'},
                status=status.HTTP_409_CONFLICT,
            )

        previous_flag = user.must_change_password
        one_time_password = _generate_one_time_password()
        with transaction.atomic():
            user.set_password(one_time_password)
            user.must_change_password = True
            user.save(update_fields=['password', 'must_change_password'])
            _revoke_all_refresh_tokens(user)
            log_audit(
                actor=request.user,
                action='user.password_reset',
                entity_type='user',
                entity_id=user.id,
                old_value={'must_change_password': previous_flag},
                new_value={'must_change_password': True},
            )

        data = UserSerializer(user).data
        data['one_time_password'] = one_time_password
        return Response(data, status=status.HTTP_200_OK)


class DepartmentListCreateView(APIView):
    """List departments for all roles (paginated) or create one (HR only)."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired]

    def get_permissions(self):
        """Restrict department creation to HR while allowing all roles to list."""
        permissions = [IsAuthenticated(), PasswordChangeNotRequired()]
        if self.request.method == 'POST':
            permissions.append(IsHR())
        return permissions

    def get(self, request):
        """Return a paginated list of departments."""
        departments = Department.objects.all()
        paginator = StandardPageNumberPagination()
        page = paginator.paginate_queryset(departments, request, view=self)
        return paginator.get_paginated_response(DepartmentSerializer(page, many=True).data)

    def post(self, request):
        """Create a department and record an audit entry."""
        serializer = DepartmentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            department = serializer.save()
            log_audit(
                actor=request.user,
                action='department.created',
                entity_type='department',
                entity_id=department.id,
                old_value=None,
                new_value={'name': department.name},
            )

        return Response(DepartmentSerializer(department).data, status=status.HTTP_201_CREATED)


class DepartmentDetailView(APIView):
    """HR-only endpoint to rename an existing department."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, IsHR]

    def patch(self, request, pk):
        """Rename a department and record an audit entry."""
        department = get_object_or_404(Department, pk=pk)
        previous_name = department.name
        serializer = DepartmentSerializer(department, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            department = serializer.save()
            log_audit(
                actor=request.user,
                action='department.updated',
                entity_type='department',
                entity_id=department.id,
                old_value={'name': previous_name},
                new_value={'name': department.name},
            )

        return Response(DepartmentSerializer(department).data, status=status.HTTP_200_OK)


class EmployeeListCreateView(APIView):
    """List employees (admin/HR/mgr, paginated) or create one (HR only)."""

    permission_classes = [
        IsAuthenticated,
        PasswordChangeNotRequired,
        (IsHR | IsSystemAdmin | IsShiftManager),
    ]

    def get_permissions(self):
        """Restrict employee creation to HR while allowing admin, HR, and mgr to list."""
        permissions = [IsAuthenticated(), PasswordChangeNotRequired()]
        if self.request.method == 'POST':
            permissions.append(IsHR())
        else:
            permissions.append((IsHR | IsSystemAdmin | IsShiftManager)())
        return permissions

    def get(self, request):
        """Return a paginated, filtered list of employees scoped by caller role."""
        today = org_today()
        queryset = Employee.objects.select_related('department').all()

        managed_shifts = None
        if request.user.role == User.Role.SHIFT_MANAGER:
            managed_shifts = managed_shifts_for(request.user, today)
            assigned_ids = active_or_future_assignments(today).filter(
                shift__in=managed_shifts
            ).values_list('employee_id', flat=True)
            queryset = queryset.filter(id__in=assigned_ids).distinct()

        department_param = request.query_params.get('department')
        if department_param is not None:
            try:
                department_uuid = uuid.UUID(department_param)
            except ValueError as exc:
                raise ValidationError({'department': 'Must be a valid UUID.'}) from exc
            queryset = queryset.filter(department_id=department_uuid)

        shift_param = request.query_params.get('shift')
        if shift_param is not None:
            try:
                shift_uuid = uuid.UUID(shift_param)
            except ValueError as exc:
                raise ValidationError({'shift': 'Must be a valid UUID.'}) from exc
            if managed_shifts is not None and not managed_shifts.filter(pk=shift_uuid).exists():
                return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
            shift_emp_ids = active_or_future_assignments(today).filter(
                shift_id=shift_uuid
            ).values_list('employee_id', flat=True)
            queryset = queryset.filter(id__in=shift_emp_ids).distinct()

        active_param = request.query_params.get('active')
        if active_param is not None:
            normalized = active_param.strip().lower()
            if normalized == 'true':
                queryset = queryset.filter(deactivated_at__isnull=True)
            elif normalized == 'false':
                queryset = queryset.filter(deactivated_at__isnull=False)
            else:
                raise ValidationError({'active': 'Must be "true" or "false".'})

        enrolled_param = request.query_params.get('enrolled')
        if enrolled_param is not None:
            normalized = enrolled_param.strip().lower()
            if normalized == 'true':
                queryset = queryset.filter(biometrics__isnull=False)
            elif normalized == 'false':
                queryset = queryset.filter(biometrics__isnull=True)
            else:
                raise ValidationError({'enrolled': 'Must be "true" or "false".'})

        paginator = StandardPageNumberPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer_cls = (
            EmployeeAdminSerializer
            if request.user.role in (User.Role.SYSTEM_ADMIN, User.Role.SHIFT_MANAGER)
            else EmployeeSerializer
        )
        return paginator.get_paginated_response(serializer_cls(page, many=True).data)

    def post(self, request):
        """Create an employee and record an audit entry."""
        serializer = EmployeeWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            employee = serializer.save()
            log_audit(
                actor=request.user,
                action='employee.created',
                entity_type='employee',
                entity_id=employee.id,
                old_value=None,
                new_value={
                    'name': employee.name,
                    'last_name': employee.last_name,
                    'department_id': str(employee.department_id),
                },
            )

        employee = Employee.objects.select_related('department').get(pk=employee.pk)
        return Response(EmployeeSerializer(employee).data, status=status.HTTP_201_CREATED)


class EmployeeDetailView(APIView):
    """HR-only endpoint to view or edit an employee."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, IsHR]

    def get(self, request, pk):
        """Return full employee details for HR."""
        employee = get_object_or_404(Employee.objects.select_related('department'), pk=pk)
        return Response(EmployeeSerializer(employee).data, status=status.HTTP_200_OK)

    def patch(self, request, pk):
        """Update employee name, last name, or department and audit the change."""
        with transaction.atomic():
            # Lock employee row before checking department or existing assignments.
            employee = get_object_or_404(
                Employee.objects.select_for_update(of=('self',)).select_related('department'),
                pk=pk,
            )
            old_value = {
                'name': employee.name,
                'last_name': employee.last_name,
                'department_id': str(employee.department_id),
            }
            serializer = EmployeeWriteSerializer(employee, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)

            new_department = serializer.validated_data.get('department', employee.department)
            if new_department.pk != employee.department_id:
                if active_or_future_assignments().filter(employee=employee).exists():
                    return Response(
                        {'detail': 'Cannot change employee department while current or future assignments exist.'},
                        status=status.HTTP_409_CONFLICT,
                    )

            employee = serializer.save()
            new_value = {
                'name': employee.name,
                'last_name': employee.last_name,
                'department_id': str(employee.department_id),
            }
            log_audit(
                actor=request.user,
                action='employee.updated',
                entity_type='employee',
                entity_id=employee.id,
                old_value=old_value,
                new_value=new_value,
            )

        employee = Employee.objects.select_related('department').get(pk=employee.pk)
        return Response(EmployeeSerializer(employee).data, status=status.HTTP_200_OK)


class EmployeeDeactivateView(APIView):
    """HR-only endpoint to deactivate an employee."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, IsHR]

    def post(self, request, pk):
        """Set deactivated_at, archive any active linked user, and audit both changes."""
        now = timezone.now()
        today = org_today()
        with transaction.atomic():
            # Lock employee row before checking deactivated_at, linked user, or assignments.
            employee = get_object_or_404(
                Employee.objects.select_for_update(of=('self',)).select_related('department'),
                pk=pk,
            )
            if employee.deactivated_at is not None:
                return Response(
                    {'detail': 'Employee is already deactivated.'},
                    status=status.HTTP_409_CONFLICT,
                )

            # Lock order: employee -> user. Check managed shifts/substitutions after locking user.
            linked_user_id = (
                User.objects.filter(employee=employee).values_list('id', flat=True).first()
            )
            linked_user = (
                User.objects.select_for_update().get(pk=linked_user_id)
                if linked_user_id is not None
                else None
            )
            if linked_user is not None:
                if Shift.objects.filter(manager=linked_user).exists():
                    return Response(
                        {'detail': 'Cannot deactivate an employee whose user manages a shift.'},
                        status=status.HTTP_409_CONFLICT,
                    )
                if active_or_future_substitutions(linked_user, today).exists():
                    return Response(
                        {'detail': 'Cannot deactivate an employee whose user holds a current or future substitution.'},
                        status=status.HTTP_409_CONFLICT,
                    )

            employee.deactivated_at = now
            employee.save(update_fields=['deactivated_at'])
            biometrics = Biometrics.objects.filter(employee=employee).first()
            if biometrics is not None:
                biometrics_id = biometrics.id
                biometrics.delete()
                log_audit(
                    actor=request.user,
                    action='biometrics.deleted',
                    entity_type='biometrics',
                    entity_id=biometrics_id,
                    old_value={'employee_id': str(employee.id), 'enrolled': True},
                    new_value={'employee_id': str(employee.id), 'enrolled': False},
                    reason='Employee deactivated',
                )
            log_audit(
                actor=request.user,
                action='employee.deactivated',
                entity_type='employee',
                entity_id=employee.id,
                old_value={'deactivated_at': None},
                new_value={'deactivated_at': employee.deactivated_at.isoformat()},
            )

            # End current assignment today and remove future assignments, both audited.
            current_assignments = ShiftAssignment.objects.filter(
                employee=employee,
                start_date__lte=today,
            ).filter(id__in=active_or_future_assignments(today).values('id'))
            for assignment in current_assignments:
                if assignment.end_date != today:
                    old_assignment = {
                        'employee_id': str(assignment.employee_id),
                        'shift_id': str(assignment.shift_id),
                        'start_date': assignment.start_date.isoformat(),
                        'end_date': assignment.end_date.isoformat() if assignment.end_date else None,
                    }
                    assignment.end_date = today
                    assignment.save(update_fields=['end_date'])
                    log_audit(
                        actor=request.user,
                        action='shift_assignment.updated',
                        entity_type='shift_assignment',
                        entity_id=assignment.id,
                        old_value=old_assignment,
                        new_value={
                            **old_assignment,
                            'end_date': today.isoformat(),
                        },
                        reason='Employee deactivated',
                    )

            future_assignments = list(
                ShiftAssignment.objects.filter(employee=employee, start_date__gt=today)
            )
            for assignment in future_assignments:
                old_assignment = {
                    'employee_id': str(assignment.employee_id),
                    'shift_id': str(assignment.shift_id),
                    'start_date': assignment.start_date.isoformat(),
                    'end_date': assignment.end_date.isoformat() if assignment.end_date else None,
                }
                assignment_id = assignment.id
                assignment.delete()
                log_audit(
                    actor=request.user,
                    action='shift_assignment.deleted',
                    entity_type='shift_assignment',
                    entity_id=assignment_id,
                    old_value=old_assignment,
                    new_value=None,
                    reason='Employee deactivated',
                )

            if linked_user is not None and linked_user.archived_at is None:
                linked_user.archived_at = now
                linked_user.save(update_fields=['archived_at'])
                _revoke_all_refresh_tokens(linked_user)
                log_audit(
                    actor=request.user,
                    action='user.archived',
                    entity_type='user',
                    entity_id=linked_user.id,
                    old_value={'archived_at': None},
                    new_value={'archived_at': linked_user.archived_at.isoformat()},
                    reason='Employee deactivated',
                )

        return Response(EmployeeSerializer(employee).data, status=status.HTTP_200_OK)
