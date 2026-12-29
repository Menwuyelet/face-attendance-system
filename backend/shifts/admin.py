"""Django admin registration for shifts, shift assignments, and manager substitutions."""

from django.contrib import admin

from .models import ManagerSubstitution, Shift, ShiftAssignment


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


@admin.register(ManagerSubstitution)
class ManagerSubstitutionAdmin(admin.ModelAdmin):
    """Expose ManagerSubstitution records in Django admin."""

    list_display = ('shift', 'substitute', 'start_date', 'end_date', 'created_by')
    list_filter = ('shift',)
