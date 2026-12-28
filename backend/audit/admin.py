"""Read-only Django admin registration for Audit entries."""

from django.contrib import admin

from .models import Audit


@admin.register(Audit)
class AuditAdmin(admin.ModelAdmin):
    """Expose audit entries as read-only records in Django admin."""

    list_display = ('action', 'entity_type', 'entity_id', 'actor', 'date', 'time')
    list_filter = ('action', 'entity_type', 'date')
    search_fields = ('action', 'entity_type', 'entity_id')
    readonly_fields = (
        'id',
        'actor',
        'action',
        'date',
        'time',
        'entity_type',
        'entity_id',
        'old_value',
        'new_value',
        'reason',
    )

    def has_add_permission(self, request) -> bool:
        """Disallow creating audit entries manually in admin."""
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        """Disallow modifying audit entries in admin."""
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        """Disallow deleting audit entries in admin."""
        return False
