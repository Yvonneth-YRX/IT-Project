"""Build deterministic demo behaviour for the complete analytics workflow."""

import random
import re
from collections import Counter
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from analytics.demo_generation import (
    ARCHETYPES,
    NEGATIVE_COMMENTS,
    NEUTRAL_COMMENTS,
    POSITIVE_COMMENTS,
    history_count_for,
    interaction_time,
    preference_positive_probability,
    steam_positive_fraction,
    weighted_sample,
)
from analytics.models import (
    AnalysisRun,
    Game,
    GameReview,
    PlayerGameInteraction,
    PlayerProfile,
    RecommendationDelivery,
    RecommendationEvent,
)


MODEL_NAME = "demo_hybrid_v1"
GENERATOR_TASK = "demo_data_generation"


class Command(BaseCommand):
    """Generate a reproducible, preference-driven demo dataset."""

    help = "Generate demo users, reviews, interactions, recommendations and feedback."

    def add_arguments(self, parser):
        parser.add_argument("--players", type=int, default=320)
        parser.add_argument("--games", type=int, default=180)
        parser.add_argument("--interactions-per-player", type=int, default=28)
        parser.add_argument("--recommendations-per-player", type=int, default=20)
        parser.add_argument("--seed", type=int, default=20260819)
        parser.add_argument(
            "--cohort",
            default="",
            help="Optional lowercase cohort label. It keeps a new generated batch separate from earlier ones.",
        )
        parser.add_argument("--clear", action="store_true")

    @transaction.atomic
    def handle(self, *args, **options):
        self.validate_options(options)
        cohort = options["cohort"].strip().lower()
        random_generator = random.Random(options["seed"])
        if options["clear"]:
            self.clear_previous_demo_data()

        games = self.select_games(options["games"])
        genre_pool = sorted({genre for game in games for genre in (game.genres or [])})
        now = timezone.now()
        profiles = self.create_players(
            options["players"], genre_pool, random_generator, now, cohort
        )
        interaction_count, review_count = self.create_review_histories(
            profiles,
            games,
            options["interactions_per_player"],
            options["seed"],
            random_generator,
            now,
            cohort,
        )
        run = AnalysisRun.objects.create(
            task_type=GENERATOR_TASK,
            method_name="preference_driven_demo_generator",
            method_version="v2",
            data_version=(
                f"demo-{cohort}-seed-{options['seed']}"
                if cohort
                else f"demo-seed-{options['seed']}"
            ),
            feature_names=["preferred_genres", "rating", "interaction_time", "recommendation_feedback", "steam_reception_context"],
            parameters={
                "seed": options["seed"],
                "cohort": cohort or "baseline",
                "players": options["players"],
                "games": len(games),
                "interactions_per_player": options["interactions_per_player"],
                "recommendations_per_player": options["recommendations_per_player"],
            },
            sample_size=interaction_count,
            reference_date=timezone.localdate(),
        )
        delivery_count, event_count = self.create_recommendation_activity(
            profiles,
            games,
            options["recommendations_per_player"],
            run,
            options["seed"],
            random_generator,
            now,
            cohort,
        )
        run.metrics = {
            "players": len(profiles),
            "review_interactions": interaction_count,
            "local_reviews": review_count,
            "recommendation_deliveries": delivery_count,
            "recommendation_events": event_count,
        }
        run.save(update_fields=["metrics"])
        self.stdout.write(self.style.SUCCESS(
            "Demo data ready: "
            f"{len(profiles)} players, {review_count} reviews, "
            f"{delivery_count} recommendation deliveries and {event_count} events."
        ))

    def validate_options(self, options):
        """Reject sizes that would produce unusable or unexpectedly large data."""
        if not 5 <= options["players"] <= 500:
            raise CommandError("players must be between 5 and 500.")
        if not 10 <= options["games"] <= 400:
            raise CommandError("games must be between 10 and 400.")
        if not 5 <= options["interactions_per_player"] <= 60:
            raise CommandError("interactions-per-player must be between 5 and 60.")
        if not 2 <= options["recommendations_per_player"] <= 40:
            raise CommandError("recommendations-per-player must be between 2 and 40.")
        cohort = options["cohort"].strip().lower()
        if cohort and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", cohort):
            raise CommandError("cohort must use lowercase letters, numbers, and hyphens only.")

    def clear_previous_demo_data(self):
        """Remove only records owned by generated demo accounts and demo runs."""
        demo_users = User.objects.filter(player_profile__data_source=PlayerProfile.DataSource.SYNTHETIC_LOCAL)
        GameReview.objects.filter(is_synthetic=True).delete()
        demo_users.delete()
        AnalysisRun.objects.filter(
            Q(task_type__in=[GENERATOR_TASK, "synthetic_local_analysis"])
            | Q(data_version__startswith="demo-")
            | Q(data_version__startswith="synthetic-")
        ).delete()
        RecommendationDelivery.objects.filter(model_name__in=[MODEL_NAME, "synthetic_local_demo"]).delete()
        RecommendationEvent.objects.filter(model_name__in=[MODEL_NAME, "synthetic_local_demo"]).delete()

    def select_games(self, limit):
        """Use reviewed games with content metadata as the demo catalogue."""
        games = list(
            Game.objects.select_related("steam_review_summary")
            .filter(steam_review_summary__total_reviews__gt=0)
            .exclude(genres=[])
            .order_by("-steam_review_summary__total_reviews", "title")[:limit]
        )
        if len(games) < 10:
            raise CommandError("Synchronise at least ten reviewed games with genre metadata first.")
        return games

    def create_players(self, count, genre_pool, random_generator, now, cohort):
        """Create player cohorts with distinct preferences and activity levels."""
        profiles = []
        for index in range(1, count + 1):
            archetype = ARCHETYPES[(index - 1) % len(ARCHETYPES)]
            available_preferences = [genre for genre in archetype["genres"] if genre in genre_pool]
            if not available_preferences:
                available_preferences = random_generator.sample(genre_pool, k=min(3, len(genre_pool)))
            username_prefix = f"demo_{cohort}" if cohort else "demo"
            username = f"{username_prefix}_player_{index:04d}"
            user = User.objects.create(username=username, email=f"{username}@demo.local", password="!")
            inactivity_days = random_generator.randint(*archetype["activity"])
            profile = PlayerProfile.objects.create(
                user=user,
                data_source=PlayerProfile.DataSource.SYNTHETIC_LOCAL,
                display_name=(
                    f"Demo {cohort.title()} Player {index:04d}"
                    if cohort
                    else f"Demo Player {index:04d}"
                ),
                segment=archetype["segment"],
                preferred_genres=available_preferences,
                genre_diversity=len(available_preferences),
                last_active_at=now - timedelta(days=inactivity_days),
            )
            profile.demo_archetype = archetype
            profiles.append(profile)
        return profiles

    def create_review_histories(self, profiles, games, interactions_per_player, seed, random_generator, now, cohort):
        """Create time-ordered reviews whose outcomes depend on player affinity."""
        interactions = []
        reviews = []
        for profile in profiles:
            preferences = set(profile.preferred_genres)
            history_count = history_count_for(
                profile.demo_archetype,
                interactions_per_player,
                random_generator,
            )
            weights = [1 + 7 * len(preferences & set(game.genres or [])) for game in games]
            selected_games = weighted_sample(
                games,
                weights,
                min(history_count, len(games)),
                random_generator,
            )
            positive_count = decisive_count = total_playtime = recent_playtime = 0
            latest_at = None
            for position, game in enumerate(selected_games):
                positive_probability = preference_positive_probability(
                    profile.demo_archetype,
                    preferences,
                    game,
                    steam_positive_fraction(game),
                )
                draw = random_generator.random()
                if draw < positive_probability:
                    rating, sentiment = random_generator.choice((4, 5)), True
                    comment = random_generator.choice(POSITIVE_COMMENTS)
                    positive_count += 1
                    decisive_count += 1
                elif draw < positive_probability + 0.1:
                    rating, sentiment = 3, None
                    comment = random_generator.choice(NEUTRAL_COMMENTS)
                else:
                    rating, sentiment = random_generator.choice((1, 2)), False
                    comment = random_generator.choice(NEGATIVE_COMMENTS)
                    decisive_count += 1
                target_inactivity_days = max(0, (now - profile.last_active_at).days)
                occurred_at = interaction_time(
                    now,
                    len(selected_games),
                    position,
                    target_inactivity_days,
                    random_generator,
                )
                playtime = random_generator.randint(*profile.demo_archetype["playtime"])
                total_playtime += playtime
                if occurred_at >= now - timedelta(days=14):
                    recent_playtime += playtime
                latest_at = max(latest_at, occurred_at) if latest_at else occurred_at
                interactions.append(PlayerGameInteraction(
                    player=profile,
                    game=game,
                    event_type=PlayerGameInteraction.EventType.REVIEW,
                    external_review_id=f"demo-{cohort or 'baseline'}-{seed}-{profile.id}-{game.id}",
                    playtime_minutes=playtime,
                    rating=Decimal(str(rating)),
                    is_recommended=sentiment,
                    language="english",
                    occurred_at=occurred_at,
                ))
                # A review is the end of a small, believable journey rather than
                # an isolated row. These earlier signals give the forecasting
                # experiment short-term activity, discovery and playtime context.
                interactions.extend([
                    PlayerGameInteraction(
                        player=profile, game=game,
                        event_type=PlayerGameInteraction.EventType.VIEW,
                        occurred_at=occurred_at - timedelta(hours=random_generator.randint(2, 72)),
                    ),
                    PlayerGameInteraction(
                        player=profile, game=game,
                        event_type=PlayerGameInteraction.EventType.CLICK,
                        occurred_at=occurred_at - timedelta(hours=random_generator.randint(1, 12)),
                    ),
                    PlayerGameInteraction(
                        player=profile, game=game,
                        event_type=PlayerGameInteraction.EventType.PLAY_SESSION,
                        playtime_minutes=max(15, playtime // 3),
                        occurred_at=occurred_at - timedelta(minutes=random_generator.randint(30, 180)),
                    ),
                ])
                reviews.append(GameReview(
                    user=profile.user,
                    game=game,
                    rating=rating,
                    is_recommended=sentiment,
                    comment=comment,
                    is_synthetic=True,
                ))
            profile.review_count = len(selected_games)
            profile.positive_rate = Decimal(str(round(positive_count * 100 / decisive_count, 2))) if decisive_count else Decimal("0")
            profile.total_playtime_minutes = total_playtime
            profile.recent_playtime_minutes = recent_playtime
            profile.last_active_at = latest_at or profile.last_active_at
            profile.save(update_fields=["review_count", "positive_rate", "total_playtime_minutes", "recent_playtime_minutes", "last_active_at"])
        PlayerGameInteraction.objects.bulk_create(interactions, batch_size=1000)
        GameReview.objects.bulk_create(reviews, batch_size=1000)
        return len(interactions), len(reviews)

    def create_recommendation_activity(self, profiles, games, recommendations_per_player, run, seed, random_generator, now, cohort):
        """Create ranked recommendations and a coherent exposure-feedback funnel."""
        deliveries = []
        for profile in profiles:
            seen_ids = set(PlayerGameInteraction.objects.filter(player=profile).values_list("game_id", flat=True))
            preferences = set(profile.preferred_genres)
            scored_games = []
            for game in games:
                if game.id in seen_ids:
                    continue
                overlap = len(preferences & set(game.genres or []))
                steam_rate = steam_positive_fraction(game)
                score = 55 * overlap / max(len(preferences), 1) + 35 * steam_rate + random_generator.uniform(0, 8)
                scored_games.append((score, game))
            scored_games.sort(key=lambda row: (-row[0], row[1].title.casefold()))
            for rank_position, (score, game) in enumerate(scored_games[:recommendations_per_player], start=1):
                # Leave enough room for the longest simulated response chain so
                # feedback timestamps can never fall after the generation time.
                served_at = now - timedelta(
                    days=random_generator.randint(0, 29),
                    hours=random_generator.randint(3, 26),
                    minutes=random_generator.randint(0, 59),
                )
                reason = f"Matches {', '.join(sorted(preferences & set(game.genres or []))) or 'catalogue interests'}."
                deliveries.append(RecommendationDelivery(
                    player=profile,
                    game=game,
                    analysis_run=run,
                    model_name=MODEL_NAME,
                    model_version="v1",
                    rank_position=rank_position,
                    score=Decimal(str(round(score, 4))),
                    reason=reason,
                    served_at=served_at,
                ))
        RecommendationDelivery.objects.bulk_create(deliveries, batch_size=1000)
        events = []
        event_mix = Counter()
        for delivery in RecommendationDelivery.objects.filter(analysis_run=run, model_name=MODEL_NAME).select_related("game", "player"):
            preferences = set(delivery.player.preferred_genres)
            common_context = {"generator_seed": seed, "cohort": cohort or "baseline"}
            events.append(RecommendationEvent(
                delivery=delivery,
                player=delivery.player,
                game=delivery.game,
                event_type=RecommendationEvent.EventType.IMPRESSION,
                model_name=MODEL_NAME,
                model_version="v1",
                rank_position=delivery.rank_position,
                context=common_context,
                occurred_at=delivery.served_at,
            ))
            event_mix[RecommendationEvent.EventType.IMPRESSION] += 1
            overlap = len(preferences & set(delivery.game.genres or []))
            affinity = overlap / max(len(preferences), 1)
            response_draw = random_generator.random()
            response_type = None
            if response_draw < 0.18 + 0.48 * affinity:
                response_type = RecommendationEvent.EventType.DETAIL_VIEW
            elif response_draw > 0.9 and affinity < 0.5:
                response_type = RecommendationEvent.EventType.DISMISS
            if response_type:
                response_at = delivery.served_at + timedelta(minutes=random_generator.randint(1, 90))
                events.append(RecommendationEvent(
                    delivery=delivery,
                    player=delivery.player,
                    game=delivery.game,
                    event_type=response_type,
                    model_name=MODEL_NAME,
                    model_version="v1",
                    rank_position=delivery.rank_position,
                    context=common_context,
                    occurred_at=response_at,
                ))
                event_mix[response_type] += 1
                if response_type == RecommendationEvent.EventType.DETAIL_VIEW and random_generator.random() < 0.18 + 0.35 * affinity:
                    events.append(RecommendationEvent(
                        delivery=delivery,
                        player=delivery.player,
                        game=delivery.game,
                        event_type=RecommendationEvent.EventType.FAVOURITE,
                        model_name=MODEL_NAME,
                        model_version="v1",
                        rank_position=delivery.rank_position,
                        context=common_context,
                        occurred_at=response_at + timedelta(minutes=random_generator.randint(1, 30)),
                    ))
                    event_mix[RecommendationEvent.EventType.FAVOURITE] += 1
        RecommendationEvent.objects.bulk_create(events, batch_size=1000)
        run.parameters = {**run.parameters, "event_mix": dict(event_mix)}
        run.save(update_fields=["parameters"])
        return len(deliveries), len(events)
