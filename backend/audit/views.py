"""API view for querying append-only audit entries with role-based scoping."""

import uuid
from datetime import date

from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.models import User
from accounts.permissions import IsHR, IsSystemAdmin, PasswordChangeNotRequired
from core.pagination import StandardPageNumberPagination

from .models import Audit
from .serializers import AuditSerializer

ADMIN_AUDIT_ENTITY_TYPES = ('user', 'device', 'biometrics')


def _parse_uuid_param(raw: str, field_name: str) -> uuid.UUID:
    """Parse a query parameter as a UUID string, raising 400 on invalid input."""
    try:
        return uuid.UUID(raw)
    except ValueError as exc:
        raise ValidationError({field_name: 'Must be a valid UUID string.'}) from exc


def _parse_date_param(raw: str, field_name: str) -> date:
    """Parse an ISO date query parameter (YYYY-MM-DD), raising 400 on invalid input."""
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValidationError({field_name: 'Must be a valid ISO date (YYYY-MM-DD).'}) from exc


class AuditListView(APIView):
    """Paginated audit log query for HR (all entries) and system_admin (user/device/biometrics)."""

    permission_classes = [IsAuthenticated, PasswordChangeNotRequired, (IsHR | IsSystemAdmin)]

    def get(self, request):
        """Return filtered, role-scoped audit entries ordered newest first."""
        queryset = Audit.objects.select_related('actor').all()
        if request.user.role == User.Role.SYSTEM_ADMIN:
            queryset = queryset.filter(entity_type__in=ADMIN_AUDIT_ENTITY_TYPES)

        entity_type = request.query_params.get('entity_type')
        if entity_type is not None:
            queryset = queryset.filter(entity_type=entity_type.strip())

        entity_id = request.query_params.get('entity_id')
        if entity_id is not None:
            queryset = queryset.filter(entity_id=_parse_uuid_param(entity_id, 'entity_id'))

        actor = request.query_params.get('actor')
        if actor is not None:
            if actor.strip().lower() == 'worker':
                queryset = queryset.filter(actor__isnull=True)
            else:
                queryset = queryset.filter(actor_id=_parse_uuid_param(actor, 'actor'))

        date_param = request.query_params.get('date')
        if date_param is not None:
            queryset = queryset.filter(date=_parse_date_param(date_param, 'date'))

        paginator = StandardPageNumberPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        return paginator.get_paginated_response(AuditSerializer(page, many=True).data)
