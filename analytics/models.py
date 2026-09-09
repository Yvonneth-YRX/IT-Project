"""Database models for the catalogue, player analytics, and audit records."""

from django.contrib.auth.models import User
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone


class PlayerProfile(models.Model):
    """Store the derived profile and preferences for one authenticated player."""

    class DataSource(models.TextChoices):
        LOCAL = "local", "Local account"
        SYNTHETIC_LOCAL = "synthetic_local", "Synthetic local test account"
        STEAM_CONNECTED = "steam_connected", "Steam-connected account"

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
    data_source = models.CharField(
        max_length=24,
        choices=DataSource.choices,
        default=DataSource.LOCAL,
    )
    steam_id = models.CharField(max_length=32, unique=True, null=True, blank=True)
    display_name = models.CharField(max_length=120)
    avatar = models.ImageField(upload_to="avatars/%Y/%m/", blank=True)
    bio = models.CharField(max_length=240, blank=True)
    segment = models.CharField(
        max_length=32,
        choices=Segment.choices,
        default=Segment.UNKNOWN,
    )
    preferred_genres = models.JSONField(default=list, blank=True)
    declared_genres = models.JSONField(default=list, blank=True)
    onboarding_completed_at = models.DateTimeField(null=True, blank=True)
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
    """Represent a Steam catalogue item and its public descriptive attributes."""

    steam_app_id = models.PositiveIntegerField(null=True, blank=True, unique=True)
    title = models.CharField(max_length=255)
    app_type = models.CharField(max_length=32, default="game")
    cover_image_url = models.URLField(max_length=500, blank=True)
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

    @property
    def cover_url(self):
        """Use the imported artwork URL, falling back to Steam's app header path."""
        if self.cover_image_url:
            return self.cover_image_url
        if self.steam_app_id:
            return (
                "https://shared.akamai.steamstatic.com/store_item_assets/"
                f"steam/apps/{self.steam_app_id}/header.jpg"
            )
        return ""

    @property
    def live_review_summary(self):
        """Return the cached Steam review evidence when it has been collected."""
        try:
            return self.steam_review_summary
        except SteamReviewSummary.DoesNotExist:
            return None


class SteamReviewSummary(models.Model):
    """Cache the latest aggregate returned by Steam's official review endpoint."""

    class PurchaseType(models.TextChoices):
        ALL = "all", "All purchases"
        STEAM = "steam", "Steam purchases"

    game = models.OneToOneField(
        Game,
        on_delete=models.CASCADE,
        related_name="steam_review_summary",
    )
    total_positive = models.PositiveIntegerField(default=0)
    total_negative = models.PositiveIntegerField(default=0)
    total_reviews = models.PositiveIntegerField(default=0)
    positive_percentage = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    review_score = models.PositiveSmallIntegerField(null=True, blank=True)
    review_score_description = models.CharField(max_length=120, blank=True)
    purchase_type = models.CharField(
        max_length=16,
        choices=PurchaseType.choices,
        default=PurchaseType.ALL,
    )
    excludes_offtopic_activity = models.BooleanField(default=True)
    fetched_at = models.DateTimeField(default=timezone.now)
    source_url = models.URLField(max_length=500)

    class Meta:
        ordering = ["-fetched_at"]

    def __str__(self):
        return f"{self.game}: {self.positive_percentage}% from {self.total_reviews} reviews"


class SteamReviewSnapshot(models.Model):
    """Preserve one daily Steam review aggregate for reproducible trend analysis."""

    game = models.ForeignKey(
        Game,
        on_delete=models.CASCADE,
        related_name="steam_review_snapshots",
    )
    snapshot_date = models.DateField()
    total_positive = models.PositiveIntegerField(default=0)
    total_negative = models.PositiveIntegerField(default=0)
    total_reviews = models.PositiveIntegerField(default=0)
    positive_percentage = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    review_score = models.PositiveSmallIntegerField(null=True, blank=True)
    review_score_description = models.CharField(max_length=120, blank=True)
    purchase_type = models.CharField(max_length=16, default=SteamReviewSummary.PurchaseType.ALL)
    excludes_offtopic_activity = models.BooleanField(default=True)
    fetched_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-snapshot_date", "game__title"]
        constraints = [
            models.UniqueConstraint(
                fields=["game", "snapshot_date", "purchase_type", "excludes_offtopic_activity"],
                name="unique_daily_steam_review_snapshot",
            )
        ]
        indexes = [
            models.Index(fields=["snapshot_date", "game"], name="steam_review_day_game_idx"),
        ]

    def __str__(self):
        return f"{self.game} Steam reviews on {self.snapshot_date}"


class GameReview(models.Model):
    """Store one editable catalogue review from each non-staff user."""

    RATING_CHOICES = [(value, f"{value} / 5") for value in range(1, 6)]

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="game_reviews",
    )
    game = models.ForeignKey(
        Game,
        on_delete=models.CASCADE,
        related_name="user_reviews",
    )
    rating = models.PositiveSmallIntegerField(choices=RATING_CHOICES)
    is_recommended = models.BooleanField(null=True, editable=False)
    comment = models.TextField(max_length=2000)
    is_synthetic = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "game"],
                name="unique_user_review_per_game",
            )
        ]
        indexes = [
            models.Index(fields=["game", "-updated_at"], name="review_game_time_idx"),
        ]

    def __str__(self):
        return f"{self.user.username} reviewed {self.game.title}"

    def save(self, *args, **kwargs):
        """Derive recommendation sentiment consistently from the five-point rating."""
        if self.rating <= 2:
            self.is_recommended = False
        elif self.rating >= 4:
            self.is_recommended = True
        else:
            self.is_recommended = None
        super().save(*args, **kwargs)

    @property
    def recommendation_label(self):
        """Return the player-facing interpretation of the rating."""
        if self.is_recommended is True:
            return "Recommended"
        if self.is_recommended is False:
            return "Not recommended"
        return "Neutral"

    @property
    def recommendation_tone(self):
        """Return a stable CSS label for the derived sentiment."""
        if self.is_recommended is True:
            return "positive"
        if self.is_recommended is False:
            return "negative"
        return "neutral"


class PlayerGameInteraction(models.Model):
    """Record a player event or imported Steam review linked to a game."""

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


class RecommendationDelivery(models.Model):
    """Record one ranked recommendation served by a named model version."""

    player = models.ForeignKey(
        PlayerProfile,
        on_delete=models.CASCADE,
        related_name="recommendation_deliveries",
    )
    game = models.ForeignKey(
        Game,
        on_delete=models.CASCADE,
        related_name="recommendation_deliveries",
    )
    analysis_run = models.ForeignKey(
        "AnalysisRun",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="recommendation_deliveries",
    )
    model_name = models.CharField(max_length=120)
    model_version = models.CharField(max_length=40, default="v1")
    rank_position = models.PositiveIntegerField()
    score = models.DecimalField(max_digits=10, decimal_places=4)
    reason = models.TextField(blank=True)
    is_shadow = models.BooleanField(default=False)
    served_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-served_at", "rank_position"]
        indexes = [
            models.Index(fields=["player", "served_at"], name="rec_del_player_time_idx"),
            models.Index(fields=["model_name", "model_version", "is_shadow"], name="rec_del_model_mode_idx"),
        ]

    def __str__(self):
        mode = "shadow" if self.is_shadow else "visible"
        return f"{self.player} -> {self.game} ({self.model_name} {mode})"


class RecommendationEvent(models.Model):
    """Store recommendation exposure and feedback with ranking context."""

    class EventType(models.TextChoices):
        IMPRESSION = "impression", "Impression"
        CLICK = "click", "Click"
        DETAIL_VIEW = "detail_view", "Detail view"
        FAVOURITE = "favourite", "Favourite"
        DISMISS = "dismiss", "Not interested"

    delivery = models.ForeignKey(
        RecommendationDelivery,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="events",
    )
    player = models.ForeignKey(
        PlayerProfile,
        on_delete=models.CASCADE,
        related_name="recommendation_events",
    )
    game = models.ForeignKey(
        Game,
        on_delete=models.CASCADE,
        related_name="recommendation_events",
    )
    event_type = models.CharField(max_length=24, choices=EventType.choices)
    model_name = models.CharField(max_length=120)
    model_version = models.CharField(max_length=40)
    rank_position = models.PositiveIntegerField()
    context = models.JSONField(default=dict, blank=True)
    occurred_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-occurred_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["delivery", "event_type"],
                condition=models.Q(delivery__isnull=False),
                name="unique_event_stage_per_delivery",
            )
        ]
        indexes = [
            models.Index(fields=["event_type", "occurred_at"], name="rec_evt_type_time_idx"),
            models.Index(fields=["player", "model_version", "occurred_at"], name="rec_evt_player_model_idx"),
        ]

    def __str__(self):
        return f"{self.player} {self.event_type} {self.game} at {self.rank_position}"


class InactivityOutcome(models.Model):
    """Store a time-bounded future-activity label for reproducible experiments."""

    player = models.ForeignKey(PlayerProfile, on_delete=models.CASCADE, related_name="inactivity_outcomes")
    snapshot_at = models.DateTimeField()
    horizon_days = models.PositiveSmallIntegerField(default=30)
    is_inactive = models.BooleanField()
    is_synthetic = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["player", "snapshot_at", "horizon_days"], name="unique_inactivity_outcome_window")]
        indexes = [models.Index(fields=["snapshot_at", "horizon_days"], name="inactive_outcome_window_idx")]


class InactivityPrediction(models.Model):
    """Persist one explainable risk score produced by a versioned analysis run."""

    player = models.ForeignKey(PlayerProfile, on_delete=models.CASCADE, related_name="inactivity_predictions")
    analysis_run = models.ForeignKey("AnalysisRun", on_delete=models.CASCADE, related_name="inactivity_predictions")
    outcome = models.ForeignKey(InactivityOutcome, null=True, blank=True, on_delete=models.SET_NULL, related_name="predictions")
    probability = models.DecimalField(max_digits=5, decimal_places=4)
    risk_level = models.CharField(max_length=16)
    explanation = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-probability", "player__display_name"]
        indexes = [models.Index(fields=["analysis_run", "risk_level"], name="inactive_prediction_run_idx")]


class ConceptProject(models.Model):
    """Save an analyst's game concept and the date of its evidence snapshot."""

    PLATFORM_CHOICES = [("", "Any platform"), ("windows", "Windows"), ("mac", "macOS"), ("linux", "Linux")]
    owner = models.ForeignKey(User, on_delete=models.CASCADE, related_name="concept_projects")
    name = models.CharField(max_length=160)
    target_genres = models.JSONField(default=list, blank=True)
    target_categories = models.JSONField(default=list, blank=True)
    target_price = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    target_platform = models.CharField(max_length=16, choices=PLATFORM_CHOICES, blank=True)
    notes = models.TextField(blank=True)
    evidence_snapshot_date = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "name"]

    def __str__(self):
        return self.name


class ImportRun(models.Model):
    """Persist the provenance, outcome, and quality evidence for one data import."""

    STATUS_CHOICES = [("running", "Running"), ("succeeded", "Succeeded"), ("failed", "Failed")]
    source_name = models.CharField(max_length=255)
    source_checksum = models.CharField(max_length=128, blank=True)
    parameters = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="running")
    rows_read = models.PositiveIntegerField(default=0)
    rows_accepted = models.PositiveIntegerField(default=0)
    rows_skipped = models.PositiveIntegerField(default=0)
    rows_failed = models.PositiveIntegerField(default=0)
    quality_summary = models.JSONField(default=dict, blank=True)
    started_at = models.DateTimeField(default=timezone.now)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-started_at"]

    def __str__(self):
        return f"{self.source_name} ({self.status})"


class AnalysisRun(models.Model):
    """Record a reproducible analytical method execution and its reported metrics."""

    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="analysis_runs")
    task_type = models.CharField(max_length=80)
    method_name = models.CharField(max_length=120)
    method_version = models.CharField(max_length=40, default="v1")
    data_version = models.CharField(max_length=120, blank=True)
    feature_names = models.JSONField(default=list, blank=True)
    parameters = models.JSONField(default=dict, blank=True)
    metrics = models.JSONField(default=dict, blank=True)
    sample_size = models.PositiveIntegerField(default=0)
    reference_date = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.task_type}: {self.method_name} {self.method_version}"
