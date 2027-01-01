"""Django app configuration for biometrics."""

from django.apps import AppConfig


class BiometricsConfig(AppConfig):
    """App configuration for employee biometric storage and enrollment APIs."""

    default_auto_field = 'django.db.models.BigAutoField'
    name = 'biometrics'
