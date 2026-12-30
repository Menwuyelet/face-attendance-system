"""Django admin registration for attendance sessions, records, and read-only events."""

from django.contrib import admin

from .models import AttendanceEvent, Record, Session


@admin.register(Session)
class SessionAdmin(admin.ModelAdmin):
    """Expose Session records in Django admin."""

    list_display = ('shift', 'date', 'type', 'status', 'opening_time', 'close_time', 'opened_at', 'closed_at')
    list_filter = ('type', 'status', 'date')


@admin.register(Record)
class RecordAdmin(admin.ModelAdmin):
    """Expose daily Record rows in Django admin."""

    list_display = ('employee', 'shift', 'date', 'status', 'check_in_at', 'check_out_at')
    list_filter = ('status', 'date')


@admin.register(AttendanceEvent)
class AttendanceEventAdmin(admin.ModelAdmin):
    """Expose append-only AttendanceEvent rows as read-only in Django admin."""

    list_display = ('employee', 'session', 'type', 'method', 'occurred_at', 'received_at')
    list_filter = ('type', 'method')
    readonly_fields = [field.name for field in AttendanceEvent._meta.fields]

    def has_add_permission(self, request):
        """Prevent manual event insertion through Django admin."""
        return False

    def has_change_permission(self, request, obj=None):
        """Prevent editing append-only events through Django admin."""
        return False

    def has_delete_permission(self, request, obj=None):
        """Prevent deleting append-only events through Django admin."""
        return False
