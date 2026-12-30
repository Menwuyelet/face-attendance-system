"""Django admin registration for capture devices (key_hash hidden/read-only)."""

from django.contrib import admin

from .models import Device


@admin.register(Device)
class DeviceAdmin(admin.ModelAdmin):
    """Expose Device records in Django admin without exposing key hashes."""

    list_display = ('name', 'department', 'active', 'revoked_at')
    list_filter = ('department', 'active')
    search_fields = ('name',)
    exclude = ('key_hash',)
    readonly_fields = ('revoked_at',)
