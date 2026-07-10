from django.contrib.auth.models import User
from django.db import models
from django.utils import timezone


class PlayerProfile(models.Model):
    class Segment(models.TextChoices):
        CASUAL = "casual", "Casual Player"
        HARDCORE = "hardcore", "Hardcore Player"
        COMPETITIVE = "competitive", "Competitive Player"
        EXPLORER = "explorer", "Explorer"
        SOCIAL = "social", "Social Player"
        UNKNOWN = "unknown", "Unknown"

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name="player_profile",
    )
    steam_id = models.CharField(max_length=32, unique=True, null=True, blank=True)
    display_name = models.CharField(max_length=120)
    segment = models.CharField(
        max_length=32,
        choices=Segment.choices,
        default=Segment.UNKNOWN,
    )
    preferred_genres = models.JSONField(default=list, blank=True)
    total_playtime_minutes = models.PositiveIntegerField(default=0)
    recent_playtime_minutes = models.PositiveIntegerField(default=0)
    review_count = models.PositiveIntegerField(default=0)
    positive_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    genre_diversity = models.PositiveIntegerField(default=0)
    last_active_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    def __str__(self):
        return self.display_name


class Game(models.Model):
    steam_app_id = models.PositiveIntegerField(null=True, blank=True, unique=True)
    title = models.CharField(max_length=255)
    app_type = models.CharField(max_length=32, default="game")
    genres = models.JSONField(default=list, blank=True)
    categories = models.JSONField(default=list, blank=True)
    developer = models.CharField(max_length=255, blank=True)
    release_date = models.DateField(null=True, blank=True)
    is_free = models.BooleanField(default=False)
    supports_windows = models.BooleanField(default=False)
    supports_mac = models.BooleanField(default=False)
    supports_linux = models.BooleanField(default=False)
    price = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    average_rating = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    popularity_score = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    recommendations_total = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["title"]

    def __str__(self):
        return self.title


class PlayerGameInteraction(models.Model):
    class EventType(models.TextChoices):
        VIEW = "view", "View"
        CLICK = "click", "Click"
        SEARCH = "search", "Search"
        FAVOURITE = "favourite", "Favourite"
        PLAY_SESSION = "play_session", "Play Session"
        REVIEW = "review", "Review"

    player = models.ForeignKey(
        PlayerProfile,
        on_delete=models.CASCADE,
        related_name="interactions",
    )
    game = models.ForeignKey(
        Game,
        on_delete=models.CASCADE,
        related_name="interactions",
    )
    event_type = models.CharField(max_length=32, choices=EventType.choices)
    external_review_id = models.CharField(max_length=64, unique=True, null=True, blank=True)
    playtime_minutes = models.PositiveIntegerField(default=0)
    rating = models.DecimalField(max_digits=3, decimal_places=1, null=True, blank=True)
    is_recommended = models.BooleanField(null=True, blank=True)
    language = models.CharField(max_length=32, blank=True)
    helpful_votes = models.PositiveIntegerField(default=0)
    funny_votes = models.PositiveIntegerField(default=0)
    occurred_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [
            models.Index(fields=["player", "occurred_at"]),
            models.Index(fields=["game", "occurred_at"]),
            models.Index(fields=["event_type", "occurred_at"]),
        ]
        ordering = ["-occurred_at"]

    def __str__(self):
        return f"{self.player} {self.event_type} {self.game}"


class RecommendationResult(models.Model):
    player = models.ForeignKey(
        PlayerProfile,
        on_delete=models.CASCADE,
        related_name="recommendations",
    )
    game = models.ForeignKey(
        Game,
        on_delete=models.CASCADE,
        related_name="recommendations",
    )
    match_score = models.DecimalField(max_digits=5, decimal_places=2)
    reason = models.TextField()
    generated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-match_score", "-generated_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["player", "game"],
                name="unique_recommendation_per_player_game",
            )
        ]

    def __str__(self):
        return f"{self.player} -> {self.game} ({self.match_score})"


class ChurnPrediction(models.Model):
    class RiskLevel(models.TextChoices):
        LOW = "low", "Low"
        MEDIUM = "medium", "Medium"
        HIGH = "high", "High"

    player = models.ForeignKey(
        PlayerProfile,
        on_delete=models.CASCADE,
        related_name="churn_predictions",
    )
    risk_level = models.CharField(max_length=16, choices=RiskLevel.choices)
    risk_score = models.DecimalField(max_digits=5, decimal_places=2)
    explanation = models.JSONField(default=list, blank=True)
    generated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-generated_at"]
        indexes = [
            models.Index(fields=["risk_level", "generated_at"]),
        ]

    def __str__(self):
        return f"{self.player} churn risk: {self.risk_level}"


class PlayerSegment(models.Model):
    player = models.ForeignKey(
        PlayerProfile,
        on_delete=models.CASCADE,
        related_name="segments",
    )
    label = models.CharField(max_length=64)
    confidence = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    features_summary = models.JSONField(default=dict, blank=True)
    generated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-generated_at"]

    def __str__(self):
        return f"{self.player}: {self.label}"


class GameTrendSnapshot(models.Model):
    game = models.ForeignKey(
        Game,
        on_delete=models.CASCADE,
        related_name="trend_snapshots",
    )
    date = models.DateField()
    genre = models.CharField(max_length=80)
    unique_players = models.PositiveIntegerField(default=0)
    play_sessions = models.PositiveIntegerField(default=0)
    total_playtime_minutes = models.PositiveIntegerField(default=0)
    average_rating = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    popularity_score = models.DecimalField(max_digits=8, decimal_places=2, default=0)

    class Meta:
        ordering = ["-date", "-popularity_score"]
        constraints = [
            models.UniqueConstraint(
                fields=["game", "date", "genre"],
                name="unique_game_trend_snapshot",
            )
        ]

    def __str__(self):
        return f"{self.game} trend on {self.date}"


class ModelEvaluationResult(models.Model):
    model_name = models.CharField(max_length=120)
    metric_name = models.CharField(max_length=120)
    metric_value = models.DecimalField(max_digits=12, decimal_places=4)
    details = models.JSONField(default=dict, blank=True)
    evaluated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-evaluated_at", "model_name", "metric_name"]

    def __str__(self):
        return f"{self.model_name}: {self.metric_name}={self.metric_value}"




