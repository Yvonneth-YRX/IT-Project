"""Application configuration for the analytics domain."""

from django.apps import AppConfig


class AnalyticsConfig(AppConfig):
    """Register the analytics application and its default key type."""
    default_auto_field = "django.db.models.BigAutoField"
    name = "analytics"
