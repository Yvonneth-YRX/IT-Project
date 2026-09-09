"""Centralise which player sources participate in operational analytics."""

from django.conf import settings

from .models import PlayerProfile


OBSERVED_USER_SOURCES = (
    PlayerProfile.DataSource.LOCAL,
    PlayerProfile.DataSource.STEAM_CONNECTED,
)


def analytics_data_mode():
    """Return the configured operational data mode."""
    return getattr(settings, "ANALYTICS_DATA_MODE", "demo")


def include_generated_data():
    """Return whether deterministic demo users should power operational views."""
    return analytics_data_mode() == "demo"


def system_user_sources():
    """Return player sources included in system-user analytics."""
    if include_generated_data():
        return OBSERVED_USER_SOURCES + (PlayerProfile.DataSource.SYNTHETIC_LOCAL,)
    return OBSERVED_USER_SOURCES
