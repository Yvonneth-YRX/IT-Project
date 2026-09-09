"""Keep player-authored reviews and the analytical interaction ledger aligned."""

from collections import Counter
from decimal import Decimal

from django.db import transaction
from django.db.models import Count, Max, Q, Sum
from django.utils import timezone

from .models import GameReview, PlayerGameInteraction, PlayerProfile


def local_review_key(review_id):
    """Return the stable external identifier used for one local review interaction."""
    return f"local-review:{review_id}"


def refresh_player_review_profile(profile):
    """Recalculate review-derived profile fields from the canonical interaction table."""
    reviews = PlayerGameInteraction.objects.filter(
        player=profile,
        event_type=PlayerGameInteraction.EventType.REVIEW,
    )
    totals = reviews.aggregate(
        review_count=Count("id"),
        positive_count=Count("id", filter=Q(is_recommended=True)),
        decisive_count=Count("id", filter=Q(is_recommended__isnull=False)),
        total_playtime=Sum("playtime_minutes"),
        last_active=Max("occurred_at"),
    )
    review_count = totals["review_count"] or 0
    positive_count = totals["positive_count"] or 0
    decisive_count = totals["decisive_count"] or 0
    genre_counts = Counter()
    all_genres = set()
    for interaction in reviews.select_related("game").only("is_recommended", "game__genres"):
        genres = interaction.game.genres or []
        all_genres.update(genres)
        if interaction.is_recommended is True:
            genre_counts.update(genres)

    profile.review_count = review_count
    profile.positive_rate = (
        Decimal(positive_count * 100 / decisive_count).quantize(Decimal("0.01"))
        if decisive_count
        else Decimal("0.00")
    )
    profile.total_playtime_minutes = totals["total_playtime"] or 0
    profile.genre_diversity = len(all_genres)
    profile.preferred_genres = [genre for genre, _ in genre_counts.most_common(5)]
    profile.last_active_at = totals["last_active"]
    profile.save(
        update_fields=[
            "review_count",
            "positive_rate",
            "total_playtime_minutes",
            "genre_diversity",
            "preferred_genres",
            "last_active_at",
        ]
    )


@transaction.atomic
def sync_local_review(review):
    """Create or update the analytical review event for a saved local review."""
    profile, _ = PlayerProfile.objects.get_or_create(
        user=review.user,
        defaults={
            "data_source": PlayerProfile.DataSource.LOCAL,
            "display_name": review.user.get_full_name() or review.user.username,
        },
    )
    PlayerGameInteraction.objects.update_or_create(
        external_review_id=local_review_key(review.id),
        defaults={
            "player": profile,
            "game": review.game,
            "event_type": PlayerGameInteraction.EventType.REVIEW,
            "rating": Decimal(review.rating),
            "is_recommended": review.is_recommended,
            "occurred_at": review.updated_at or timezone.now(),
        },
    )
    refresh_player_review_profile(profile)
    return profile


@transaction.atomic
def delete_local_review(review):
    """Remove a local review and its analytical event, then refresh the profile."""
    profile = PlayerProfile.objects.filter(user=review.user).first()
    PlayerGameInteraction.objects.filter(
        external_review_id=local_review_key(review.id)
    ).delete()
    review.delete()
    if profile:
        refresh_player_review_profile(profile)
