"""Django admin configuration for operational and analytical records."""

from django.contrib import admin

from .models import (
    AnalysisRun,
    ConceptProject,
    Game,
    GameReview,
    ImportRun,
    InactivityOutcome,
    InactivityPrediction,
    PlayerGameInteraction,
    PlayerProfile,
    RecommendationDelivery,
    RecommendationEvent,
    SteamReviewSnapshot,
    SteamReviewSummary,
)


@admin.register(PlayerProfile)
class PlayerProfileAdmin(admin.ModelAdmin):
    """Expose searchable player profile summaries to administrators."""
    list_display = ("display_name", "data_source", "steam_id", "segment", "review_count", "positive_rate", "last_active_at")
    search_fields = ("display_name", "steam_id", "user__username")
    list_filter = ("data_source", "segment")


@admin.register(Game)
class GameAdmin(admin.ModelAdmin):
    """Provide catalogue lookup by title, developer, or Steam app ID."""
    list_display = ("title", "steam_app_id", "average_rating", "popularity_score", "price", "is_free")
    search_fields = ("title", "developer", "=steam_app_id")


@admin.register(GameReview)
class GameReviewAdmin(admin.ModelAdmin):
    """Allow staff to inspect user reviews without creating reviews in the player UI."""

    list_display = ("game", "user", "rating", "is_recommended", "is_synthetic", "updated_at")
    list_filter = ("rating", "is_recommended", "is_synthetic", "updated_at")
    search_fields = ("game__title", "user__username", "comment")


@admin.register(SteamReviewSummary)
class SteamReviewSummaryAdmin(admin.ModelAdmin):
    """Expose the current Steam aggregate and its collection scope."""

    list_display = (
        "game",
        "positive_percentage",
        "total_positive",
        "total_negative",
        "total_reviews",
        "purchase_type",
        "fetched_at",
    )
    list_filter = ("purchase_type", "excludes_offtopic_activity", "fetched_at")
    search_fields = ("game__title", "=game__steam_app_id")


@admin.register(SteamReviewSnapshot)
class SteamReviewSnapshotAdmin(admin.ModelAdmin):
    """Allow daily Steam evidence snapshots to be audited without editing them."""

    list_display = (
        "game",
        "snapshot_date",
        "positive_percentage",
        "total_reviews",
        "purchase_type",
    )
    list_filter = ("snapshot_date", "purchase_type", "excludes_offtopic_activity")
    search_fields = ("game__title", "=game__steam_app_id")


@admin.register(PlayerGameInteraction)
class PlayerGameInteractionAdmin(admin.ModelAdmin):
    """Support inspection of imported reviews and other player events."""
    list_display = ("player", "game", "event_type", "playtime_minutes", "is_recommended", "occurred_at")
    list_filter = ("event_type", "is_recommended", "language", "occurred_at")
    search_fields = ("player__display_name", "game__title")


@admin.register(RecommendationDelivery)
class RecommendationDeliveryAdmin(admin.ModelAdmin):
    """Expose visible and shadow rankings for audit and comparison."""

    list_display = ("player", "game", "model_name", "model_version", "rank_position", "is_shadow", "served_at")
    list_filter = ("model_name", "model_version", "is_shadow")


@admin.register(RecommendationEvent)
class RecommendationEventAdmin(admin.ModelAdmin):
    """Expose recommendation impressions and explicit player feedback."""

    list_display = ("player", "game", "event_type", "model_version", "rank_position", "occurred_at")
    list_filter = ("event_type", "model_version")


@admin.register(ConceptProject)
class ConceptProjectAdmin(admin.ModelAdmin):
    """Allow staff to locate saved concept briefs and evidence dates."""
    list_display = ("name", "owner", "target_price", "target_platform", "evidence_snapshot_date", "updated_at")
    search_fields = ("name", "owner__username")


@admin.register(ImportRun)
class ImportRunAdmin(admin.ModelAdmin):
    """Expose import outcomes and row counts for provenance checks."""
    list_display = ("source_name", "status", "rows_read", "rows_accepted", "rows_skipped", "rows_failed", "started_at")
    list_filter = ("status", "started_at")


@admin.register(AnalysisRun)
class AnalysisRunAdmin(admin.ModelAdmin):
    """Expose versioned analysis methods, samples, and reference dates."""
    list_display = ("task_type", "method_name", "method_version", "sample_size", "reference_date", "created_at")
    list_filter = ("task_type", "method_name", "created_at")


@admin.register(InactivityOutcome)
class InactivityOutcomeAdmin(admin.ModelAdmin):
    list_display = ("player", "snapshot_at", "horizon_days", "is_inactive", "is_synthetic")
    list_filter = ("horizon_days", "is_inactive", "is_synthetic")


@admin.register(InactivityPrediction)
class InactivityPredictionAdmin(admin.ModelAdmin):
    list_display = ("player", "analysis_run", "probability", "risk_level", "created_at")
    list_filter = ("risk_level", "analysis_run")
