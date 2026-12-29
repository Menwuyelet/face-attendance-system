"""Django admin registration for leave records."""

from django.contrib import admin

from .models import Leave


@admin.register(Leave)
class LeaveAdmin(admin.ModelAdmin):
    """Expose Leave records in Django admin."""

    list_display = ('employee', 'start_date', 'end_date', 'reason')
    search_fields = ('employee__name', 'employee__last_name', 'reason')
