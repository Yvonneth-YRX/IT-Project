from django.contrib import admin

from .models import (
    ChurnPrediction,
    Game,
    GameTrendSnapshot,
    ModelEvaluationResult,
    PlayerGameInteraction,
    PlayerProfile,
    PlayerSegment,
    RecommendationResult,
)


@admin.register(PlayerProfile)
class PlayerProfileAdmin(admin.ModelAdmin):
    list_display = ("display_name", "steam_id", "segment", "review_count", "positive_rate", "last_active_at")
    search_fields = ("display_name", "steam_id", "user__username")
    list_filter = ("segment",)


@admin.register(Game)
class GameAdmin(admin.ModelAdmin):
    list_display = ("title", "steam_app_id", "average_rating", "popularity_score", "price", "is_free")
    search_fields = ("title", "developer", "=steam_app_id")


@admin.register(PlayerGameInteraction)
class PlayerGameInteractionAdmin(admin.ModelAdmin):
    list_display = ("player", "game", "event_type", "playtime_minutes", "is_recommended", "occurred_at")
    list_filter = ("event_type", "is_recommended", "language", "occurred_at")
    search_fields = ("player__display_name", "game__title")


@admin.register(RecommendationResult)
class RecommendationResultAdmin(admin.ModelAdmin):
    list_display = ("player", "game", "match_score", "generated_at")
    search_fields = ("player__display_name", "game__title")


@admin.register(ChurnPrediction)
class ChurnPredictionAdmin(admin.ModelAdmin):
    list_display = ("player", "risk_level", "risk_score", "generated_at")
    list_filter = ("risk_level",)
    search_fields = ("player__display_name",)


@admin.register(PlayerSegment)
class PlayerSegmentAdmin(admin.ModelAdmin):
    list_display = ("player", "label", "confidence", "generated_at")
    search_fields = ("player__display_name", "label")


@admin.register(GameTrendSnapshot)
class GameTrendSnapshotAdmin(admin.ModelAdmin):
    list_display = (
        "game",
        "date",
        "genre",
        "unique_players",
        "play_sessions",
        "popularity_score",
    )
    list_filter = ("date", "genre")
    search_fields = ("game__title",)


@admin.register(ModelEvaluationResult)
class ModelEvaluationResultAdmin(admin.ModelAdmin):
    list_display = ("model_name", "metric_name", "metric_value", "evaluated_at")
    list_filter = ("model_name",)


