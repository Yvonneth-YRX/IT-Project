"""Serving and feedback helpers for auditable recommendation experiments."""

from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import PlayerGameInteraction, RecommendationDelivery, RecommendationEvent


VISIBLE_MODEL_NAME = "catalogue_recommendation_mix"
VISIBLE_MODEL_VERSION = "v2"


def latest_explicit_preferences(player):
    """Return the player's latest saved or dismissed state for each game."""
    events = (
        RecommendationEvent.objects.filter(
            player=player,
            event_type__in=(
                RecommendationEvent.EventType.FAVOURITE,
                RecommendationEvent.EventType.DISMISS,
            ),
        )
        .select_related("game", "game__steam_review_summary", "delivery")
        .order_by("-occurred_at", "-id")
    )
    latest_by_game = {}
    for event in events:
        latest_by_game.setdefault(event.game_id, event)
    return latest_by_game


@transaction.atomic
def record_game_preference(player, game, event_type, delivery=None):
    """Store a current save or dismiss choice from any game-facing page."""
    allowed = {
        RecommendationEvent.EventType.FAVOURITE,
        RecommendationEvent.EventType.DISMISS,
    }
    if event_type not in allowed:
        raise ValueError("Unsupported game preference event.")
    if delivery is not None:
        if delivery.game_id != game.id:
            raise ValueError("The recommendation delivery does not match this game.")
        return record_recommendation_feedback(player, delivery, event_type)

    # Keep the earlier choice. The library reads the newest event, while the
    # full sequence remains available when recommendation results are reviewed.
    event = RecommendationEvent.objects.create(
        player=player,
        game=game,
        event_type=event_type,
        model_name="direct_game_preference",
        model_version="v1",
        rank_position=1,
        context={"page": "game_detail"},
    )

    if event_type == RecommendationEvent.EventType.FAVOURITE:
        PlayerGameInteraction.objects.get_or_create(
            player=player,
            game=game,
            event_type=PlayerGameInteraction.EventType.FAVOURITE,
            defaults={"is_recommended": True},
        )
    else:
        PlayerGameInteraction.objects.filter(
            player=player,
            game=game,
            event_type=PlayerGameInteraction.EventType.FAVOURITE,
        ).delete()
    return event


def record_visible_impressions(player, recommendations, page="my_recommendations"):
    """Create one visible delivery per game within a short browsing session."""
    served_at = timezone.now()
    recent_cutoff = served_at - timedelta(minutes=30)
    recent_deliveries = {}
    for delivery in RecommendationDelivery.objects.filter(
        player=player,
        model_name=VISIBLE_MODEL_NAME,
        model_version=VISIBLE_MODEL_VERSION,
        is_shadow=False,
        served_at__gte=recent_cutoff,
        game_id__in=[recommendation.game_id for recommendation in recommendations],
    ).order_by("-served_at"):
        recent_deliveries.setdefault(delivery.game_id, delivery)
    new_deliveries = RecommendationDelivery.objects.bulk_create(
        [
            RecommendationDelivery(
                player=player,
                game=recommendation.game,
                model_name=VISIBLE_MODEL_NAME,
                model_version=VISIBLE_MODEL_VERSION,
                rank_position=rank_position,
                score=recommendation.score,
                reason=recommendation.reason,
                is_shadow=False,
                served_at=served_at,
            )
            for rank_position, recommendation in enumerate(recommendations, start=1)
            if recommendation.game_id not in recent_deliveries
        ]
    )
    RecommendationEvent.objects.bulk_create(
        [
            RecommendationEvent(
                delivery=delivery,
                player=player,
                game=delivery.game,
                event_type=RecommendationEvent.EventType.IMPRESSION,
                model_name=delivery.model_name,
                model_version=delivery.model_version,
                rank_position=delivery.rank_position,
                context={"page": page},
                occurred_at=served_at,
            )
            for delivery in new_deliveries
        ]
    )
    return {
        **recent_deliveries,
        **{delivery.game_id: delivery for delivery in new_deliveries},
    }


@transaction.atomic
def record_recommendation_feedback(player, delivery, event_type):
    """Persist explicit feedback and mirror supported events into player history."""
    allowed = {
        RecommendationEvent.EventType.CLICK,
        RecommendationEvent.EventType.DETAIL_VIEW,
        RecommendationEvent.EventType.FAVOURITE,
        RecommendationEvent.EventType.DISMISS,
    }
    if event_type not in allowed:
        raise ValueError("Unsupported recommendation feedback event.")
    if delivery.player_id != player.id or delivery.is_shadow:
        raise ValueError("Feedback must belong to a visible delivery for this player.")

    # A save and a dismissal are a single changing preference. We retain both
    # events for audit purposes and use the newest one as the current state.
    if event_type in {
        RecommendationEvent.EventType.FAVOURITE,
        RecommendationEvent.EventType.DISMISS,
    }:
        if event_type == RecommendationEvent.EventType.DISMISS:
            PlayerGameInteraction.objects.filter(
                player=player,
                game=delivery.game,
                event_type=PlayerGameInteraction.EventType.FAVOURITE,
            ).delete()

    event, created = RecommendationEvent.objects.get_or_create(
        delivery=delivery,
        event_type=event_type,
        defaults={
            "player": player,
            "game": delivery.game,
            "model_name": delivery.model_name,
            "model_version": delivery.model_version,
            "rank_position": delivery.rank_position,
            "context": {"page": "my_recommendations"},
        },
    )
    interaction_types = {
        RecommendationEvent.EventType.CLICK: PlayerGameInteraction.EventType.CLICK,
        RecommendationEvent.EventType.DETAIL_VIEW: PlayerGameInteraction.EventType.VIEW,
        RecommendationEvent.EventType.FAVOURITE: PlayerGameInteraction.EventType.FAVOURITE,
    }
    interaction_type = interaction_types.get(event_type)
    if interaction_type and created:
        PlayerGameInteraction.objects.get_or_create(
            player=player,
            game=delivery.game,
            event_type=interaction_type,
            defaults={"is_recommended": True},
        )
    elif not created:
        # A repeated action on the same card is still the latest choice.
        event.occurred_at = timezone.now()
        event.save(update_fields=["occurred_at"])
    return event
