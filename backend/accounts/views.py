import secrets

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

from .models import User
from .permissions import IsSystemAdmin, PasswordChangeNotRequired
from .serializers import (
    ActiveUserTokenRefreshSerializer,
    ChangePasswordSerializer,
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
        """List all user accounts without credentials."""
        users = User.objects.all()
        return Response(UserSerializer(users, many=True).data, status=status.HTTP_200_OK)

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
        """Archive the target user (forbidding self-archive) and audit the change."""
        user = get_object_or_404(User, pk=pk)
        if user.pk == request.user.pk:
            raise PermissionDenied('You cannot archive your own account.')
        if user.archived_at is not None:
            return Response(
                {'detail': 'User is already archived.'},
                status=status.HTTP_409_CONFLICT,
            )

        with transaction.atomic():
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
        """Clear archived_at on an archived user and audit the change."""
        user = get_object_or_404(User, pk=pk)
        if user.archived_at is None:
            return Response(
                {'detail': 'User is not archived.'},
                status=status.HTTP_409_CONFLICT,
            )

        previous_archived_at = user.archived_at
        with transaction.atomic():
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
