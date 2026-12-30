"""App configuration for capture devices."""

from django.apps import AppConfig


class DevicesConfig(AppConfig):
    """Register the devices Django application."""

    default_auto_field = 'django.db.models.BigAutoField'
    name = 'devices'
