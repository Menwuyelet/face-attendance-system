"""Django admin registration for shifts and shift assignments."""

from django.contrib import admin

from .models import Shift, ShiftAssignment


@admin.register(Shift)
class ShiftAdmin(admin.ModelAdmin):
    """Expose Shift records in Django admin."""

    list_display = ('name', 'department', 'manager', 'start_time', 'end_time', 'grace_period')
    list_filter = ('department',)
    search_fields = ('name',)


@admin.register(ShiftAssignment)
class ShiftAssignmentAdmin(admin.ModelAdmin):
    """Expose ShiftAssignment records in Django admin."""

    list_display = ('employee', 'shift', 'start_date', 'end_date')
    list_filter = ('shift',)
