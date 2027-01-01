"""Django admin registration for Biometrics without exposing raw embedding data."""

from django.contrib import admin

from .models import Biometrics


@admin.register(Biometrics)
class BiometricsAdmin(admin.ModelAdmin):
    """Read-safe admin listing for encrypted biometric records."""

    list_display = ('id', 'employee')
    search_fields = ('employee__name', 'employee__last_name')
    exclude = ('encrypted_data',)
    readonly_fields = ('id', 'employee')

    def has_add_permission(self, request):
        """Force biometric enrollment through the validated API endpoint."""
        return False

    def has_change_permission(self, request, obj=None):
        """Prevent manual edits to encrypted embeddings in Django admin."""
        return False
