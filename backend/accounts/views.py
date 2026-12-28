from django.db import transaction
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

from .models import User
from .serializers import (
    ActiveUserTokenRefreshSerializer,
    ChangePasswordSerializer,
    LoginSerializer,
    LogoutSerializer,
    MeSerializer,
)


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
    # TODO: Confirm whether users with must_change_password=True may call logout once that permission class is added.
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
    # TODO: Keep this endpoint accessible when adding the permission class that blocks must_change_password=True users.
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = ChangePasswordSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)

        user = request.user
        with transaction.atomic():
            user.set_password(serializer.validated_data['new_password'])
            user.must_change_password = False
            user.save(update_fields=['password', 'must_change_password'])

            existing_token_ids = list(
                OutstandingToken.objects.filter(user=user).values_list('id', flat=True)
            )
            BlacklistedToken.objects.bulk_create(
                [BlacklistedToken(token_id=token_id) for token_id in existing_token_ids],
                ignore_conflicts=True,
            )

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
    # TODO: Apply the must_change_password permission class here (via REST_FRAMEWORK default or explicitly) once written.
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = User.objects.select_related('employee__department').get(pk=request.user.pk)
        return Response(MeSerializer(user).data, status=status.HTTP_200_OK)
