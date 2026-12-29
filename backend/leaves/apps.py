"""App configuration for leave management."""

from django.apps import AppConfig


class LeavesConfig(AppConfig):
    """Register the leaves Django application."""

    default_auto_field = 'django.db.models.BigAutoField'
    name = 'leaves'
