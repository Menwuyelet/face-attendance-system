"""App configuration for attendance tracking."""

from django.apps import AppConfig


class AttendanceConfig(AppConfig):
    """Register the attendance Django application."""

    default_auto_field = 'django.db.models.BigAutoField'
    name = 'attendance'
