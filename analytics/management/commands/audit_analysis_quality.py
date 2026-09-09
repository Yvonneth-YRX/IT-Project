"""Check analytical invariants before refreshing dashboards or ML results."""

from collections import Counter
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, F, Max, Min, Q
from django.utils import timezone

from analytics.models import (
    AnalysisRun,
    GameReview,
    PlayerGameInteraction,
    PlayerProfile,
    RecommendationEvent,
    SteamReviewSummary,
)


class Command(BaseCommand):
    """Report data faults that can change denominators, labels, or model samples."""

    help = "Audit analytical grains, derived fields, event joins and demo-data shape."

    def handle(self, *args, **options):
        failures = []
        warnings = []

        steam_total_mismatch = SteamReviewSummary.objects.exclude(
            total_reviews=F("total_positive") + F("total_negative")
        ).count()
        self.record_check(
            failures,
            steam_total_mismatch == 0,
            "Steam positive and negative counts reconcile with total reviews",
            steam_total_mismatch,
        )

        steam_percentage_mismatch = 0
        for positive, total, stored in SteamReviewSummary.objects.filter(
            total_reviews__gt=0
        ).values_list("total_positive", "total_reviews", "positive_percentage"):
            expected = (Decimal(positive) * Decimal("100") / Decimal(total)).quantize(
                Decimal("0.01")
            )
            if stored is None or abs(stored - expected) > Decimal("0.01"):
                steam_percentage_mismatch += 1
        self.record_check(
            failures,
            steam_percentage_mismatch == 0,
            "Steam positive percentages match their count denominator",
            steam_percentage_mismatch,
        )

        sentiment_mismatch = GameReview.objects.filter(
            Q(rating__lte=2) & ~Q(is_recommended=False)
            | Q(rating=3) & ~Q(is_recommended=None)
            | Q(rating__gte=4) & ~Q(is_recommended=True)
        ).count()
        self.record_check(
            failures,
            sentiment_mismatch == 0,
            "Local review sentiment matches the 1-5 rating rule",
            sentiment_mismatch,
        )

        invalid_ratings = GameReview.objects.filter(
            Q(rating__lt=1) | Q(rating__gt=5)
        ).count()
        self.record_check(
            failures,
            invalid_ratings == 0,
            "Local review ratings remain inside the 1-5 scale",
            invalid_ratings,
        )

        review_source_mismatch = GameReview.objects.filter(
            Q(is_synthetic=True)
            & ~Q(user__player_profile__data_source=PlayerProfile.DataSource.SYNTHETIC_LOCAL)
            | Q(is_synthetic=False)
            & Q(user__player_profile__data_source=PlayerProfile.DataSource.SYNTHETIC_LOCAL)
        ).count()
        self.record_check(
            failures,
            review_source_mismatch == 0,
            "Generated and observed local reviews remain source-separated",
            review_source_mismatch,
        )

        local_review_interaction_mismatches = 0
        for review in GameReview.objects.filter(is_synthetic=False).select_related(
            "user__player_profile"
        ):
            profile = getattr(review.user, "player_profile", None)
            if not profile or not PlayerGameInteraction.objects.filter(
                external_review_id=f"local-review:{review.id}",
                player=profile,
                game=review.game,
                event_type=PlayerGameInteraction.EventType.REVIEW,
                rating=review.rating,
                is_recommended=review.is_recommended,
            ).exists():
                local_review_interaction_mismatches += 1
        self.record_check(
            failures,
            local_review_interaction_mismatches == 0,
            "Observed local reviews match their analytical interaction",
            local_review_interaction_mismatches,
        )

        duplicate_event_stages = (
            RecommendationEvent.objects.exclude(delivery_id=None)
            .values("delivery_id", "event_type")
            .annotate(total=Count("id"))
            .filter(total__gt=1)
            .count()
        )
        self.record_check(
            failures,
            duplicate_event_stages == 0,
            "Recommendation stages are unique per delivery",
            duplicate_event_stages,
        )

        delivery_mismatch = RecommendationEvent.objects.exclude(delivery_id=None).filter(
            ~Q(player_id=F("delivery__player_id"))
            | ~Q(game_id=F("delivery__game_id"))
            | ~Q(model_name=F("delivery__model_name"))
            | ~Q(model_version=F("delivery__model_version"))
            | ~Q(rank_position=F("delivery__rank_position"))
        ).count()
        self.record_check(
            failures,
            delivery_mismatch == 0,
            "Recommendation events agree with their delivery context",
            delivery_mismatch,
        )

        event_before_delivery = RecommendationEvent.objects.exclude(
            delivery_id=None
        ).filter(occurred_at__lt=F("delivery__served_at")).count()
        self.record_check(
            failures,
            event_before_delivery == 0,
            "Recommendation feedback does not precede its exposure",
            event_before_delivery,
        )

        future_events = PlayerGameInteraction.objects.filter(
            occurred_at__gt=timezone.now()
        ).count() + RecommendationEvent.objects.filter(occurred_at__gt=timezone.now()).count()
        self.record_check(
            failures,
            future_events == 0,
            "Behavioural events are not dated in the future",
            future_events,
        )

        aggregate_mismatches = 0
        review_rows = (
            PlayerGameInteraction.objects.filter(
                event_type=PlayerGameInteraction.EventType.REVIEW
            )
            .values("player_id")
            .annotate(
                reviews=Count("id"),
                positives=Count("id", filter=Q(is_recommended=True)),
                decisive=Count("id", filter=Q(is_recommended__isnull=False)),
            )
        )
        expected_by_player = {
            row["player_id"]: (
                row["reviews"],
                (
                    Decimal(row["positives"])
                    * Decimal("100")
                    / Decimal(row["decisive"])
                ).quantize(Decimal("0.01"))
                if row["decisive"]
                else Decimal("0"),
            )
            for row in review_rows
        }
        operational_profiles = PlayerProfile.objects.all()
        for profile_id, reviews, positive_rate in operational_profiles.values_list(
            "id", "review_count", "positive_rate"
        ):
            expected = expected_by_player.get(profile_id, (0, Decimal("0")))
            if reviews != expected[0] or abs(positive_rate - expected[1]) > Decimal("0.01"):
                aggregate_mismatches += 1
        self.record_check(
            failures,
            aggregate_mismatches == 0,
            "Player profile review aggregates match interaction records",
            aggregate_mismatches,
        )

        synthetic_profiles = PlayerProfile.objects.filter(
            data_source=PlayerProfile.DataSource.SYNTHETIC_LOCAL
        )
        if synthetic_profiles.exists():
            history_sizes = Counter(
                PlayerGameInteraction.objects.filter(
                    player__data_source=PlayerProfile.DataSource.SYNTHETIC_LOCAL,
                    event_type=PlayerGameInteraction.EventType.REVIEW,
                )
                .values("player_id")
                .annotate(total=Count("id"))
                .values_list("total", flat=True)
            )
            if len(history_sizes) < 2:
                warnings.append("Synthetic histories all have the same length")
            activity_range = synthetic_profiles.aggregate(
                oldest=Min("last_active_at"),
                newest=Max("last_active_at"),
            )
            if activity_range["oldest"] and activity_range["newest"]:
                if (activity_range["newest"] - activity_range["oldest"]).days < 14:
                    warnings.append("Synthetic last-activity dates cover fewer than 14 days")

        latest_methods = {}
        for run in AnalysisRun.objects.filter(
            task_type="recommendation_evaluation",
            method_name__in=["global_popularity", "genre_overlap", "content_v2"],
        ).order_by("-created_at", "-id"):
            latest_methods.setdefault(run.method_name, run)
        if len(latest_methods) == 3:
            versions = {
                (run.data_version, run.sample_size, run.reference_date)
                for run in latest_methods.values()
            }
            self.record_check(
                failures,
                len(versions) == 1,
                "Latest recommendation methods use the same cohort and reference date",
                len(versions),
            )

        latest_stability = AnalysisRun.objects.filter(
            task_type="stability_evaluation",
            method_name="multi_seed_scale_validation",
        ).first()
        if latest_stability:
            scenarios = (latest_stability.metrics or {}).get("scenarios", [])
            generator_matches = bool(scenarios) and all(
                "history_size_range" in scenario
                and "inactivity_days_range" in scenario
                for scenario in scenarios
            )
            self.record_check(
                failures,
                generator_matches,
                "Stability scenarios use the same history and inactivity dimensions as demo data",
                sum(
                    1
                    for scenario in scenarios
                    if "history_size_range" not in scenario
                    or "inactivity_days_range" not in scenario
                ),
            )

        for message in warnings:
            self.stdout.write(self.style.WARNING(f"WARN: {message}"))
        if failures:
            raise CommandError("Analysis quality audit failed: " + "; ".join(failures))
        self.stdout.write(self.style.SUCCESS("Analysis quality audit passed."))

    def record_check(self, failures, passed, label, affected):
        """Print one invariant and retain any failure for a non-zero command exit."""
        if passed:
            self.stdout.write(self.style.SUCCESS(f"PASS: {label}"))
        else:
            self.stdout.write(self.style.ERROR(f"FAIL: {label} ({affected} affected)"))
            failures.append(f"{label} ({affected})")
