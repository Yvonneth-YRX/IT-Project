"""HTTP views and presentation helpers for public, player, and staff workflows."""

from collections import Counter
from datetime import timedelta
from decimal import Decimal
import math
from statistics import median
from types import SimpleNamespace

from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.views import redirect_to_login
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.db.models import Avg, Count, Q, Sum
from django.db.models.functions import TruncDate
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from .forms import (
    COMMON_GAME_GENRES,
    GameReviewForm,
    PlayerOnboardingForm,
    PlayerProfileForm,
    PlayerRegistrationForm,
)
from .data_mode import include_generated_data, system_user_sources
from .models import (
    AnalysisRun,
    ConceptProject,
    Game,
    GameReview,
    ImportRun,
    InactivityPrediction,
    PlayerGameInteraction,
    PlayerProfile,
    RecommendationDelivery,
    RecommendationEvent,
    SteamReviewSummary,
)
from .model_policy import recommendation_serving_status
from .recommendation_tracking import (
    latest_explicit_preferences,
    record_game_preference,
    record_recommendation_feedback,
    record_visible_impressions,
)
from .review_tracking import delete_local_review, sync_local_review


PUBLIC_GAME_LIMIT = 120
GAME_CATALOGUE_PAGE_SIZE = 90
GAME_REVIEW_PAGE_SIZE = 10
PLAYER_LIBRARY_PAGE_SIZE = 18
def staff_required(view_func):
    """Require authentication and staff status for an analytical workspace."""
    return login_required(user_passes_test(lambda user: user.is_staff)(view_func))


def percent(value, total):
    """Return a display-safe percentage capped at 100."""
    if not total:
        return 0
    # Capping prevents malformed or overlapping aggregates from breaking chart widths.
    return min(100, round((float(value or 0) / float(total)) * 100, 1))


def wilson_lower_bound(positive, total, z=1.96):
    """Rank positive shares conservatively so tiny samples do not dominate."""
    if not total:
        return 0.0
    proportion = positive / total
    denominator = 1 + (z * z / total)
    centre = proportion + (z * z / (2 * total))
    margin = z * math.sqrt(
        (proportion * (1 - proportion) + z * z / (4 * total)) / total
    )
    return (centre - margin) / denominator


def chart_rows(rows, value_key="total", total=None):
    """Attach percentage values to aggregate rows used by templates."""
    rows = list(rows)
    base = total if total is not None else sum(row.get(value_key) or 0 for row in rows)
    for row in rows:
        row["percent"] = percent(row.get(value_key) or 0, base)
    return rows


def scaled_rows(rows, value_key, output_key="bar_width"):
    """Scale a numeric field against the largest row for relative bar charts."""
    rows = list(rows)
    max_value = max([float(row.get(value_key) or 0) for row in rows] or [0])
    for row in rows:
        row[output_key] = percent(row.get(value_key) or 0, max_value)
    return rows


def latest_ml_runs_by_method():
    """Return only the newest run for each ML task and method."""
    latest = {}
    runs = AnalysisRun.objects.filter(
        task_type__in=["recommendation_evaluation", "player_clustering"]
    ).order_by("-created_at", "-id")
    for run in runs:
        latest.setdefault((run.task_type, run.method_name), run)
    return list(latest.values())


def assign_cluster_profile_labels(profiles):
    """Name behavioural groups from engagement and satisfaction together."""
    if not profiles:
        return profiles

    labelled = []
    regular_profiles = [profile for profile in profiles if profile["share"] >= 2]
    total_players = sum(profile["size"] for profile in regular_profiles)
    engagement_centre = (
        sum(profile["total_hours"] * profile["size"] for profile in regular_profiles)
        / max(total_players, 1)
    )
    satisfaction_centre = (
        sum(profile["positive_rate"] * profile["size"] for profile in regular_profiles)
        / max(total_players, 1)
    )
    engagement_margin = max(10.0, engagement_centre * 0.1)
    satisfaction_margin = 5.0
    label_map = {
        ("high", "high"): (
            "Loyal enthusiasts",
            "Higher playtime and a higher positive-review rate than the current audience average.",
        ),
        ("high", "low"): (
            "Engaged critics",
            "Higher playtime but a lower positive-review rate than the current audience average.",
        ),
        ("low", "high"): (
            "Satisfied casuals",
            "Lower playtime but a higher positive-review rate than the current audience average.",
        ),
        ("low", "low"): (
            "Low-engagement critics",
            "Lower playtime and a lower positive-review rate than the current audience average.",
        ),
        ("high", "mid"): (
            "Highly active players",
            "Higher playtime with a positive-review rate close to the current audience average.",
        ),
        ("mid", "high"): (
            "Positive core players",
            "Typical playtime with a higher positive-review rate than the current audience average.",
        ),
        ("mid", "low"): (
            "Selective core players",
            "Typical playtime with a lower positive-review rate than the current audience average.",
        ),
        ("low", "mid"): (
            "Light players",
            "Lower playtime with a positive-review rate close to the current audience average.",
        ),
        ("mid", "mid"): (
            "Core players",
            "Playtime and positive-review rate are both close to the current audience average.",
        ),
    }
    for profile in profiles:
        if profile["share"] < 2:
            profile["label"] = "Small specialist group"
            profile["meaning"] = (
                "A small group with an unusual activity pattern that should be reviewed separately."
            )
            continue
        engagement = (
            "high"
            if profile["total_hours"] > engagement_centre + engagement_margin
            else "low"
            if profile["total_hours"] < engagement_centre - engagement_margin
            else "mid"
        )
        satisfaction = (
            "high"
            if profile["positive_rate"] > satisfaction_centre + satisfaction_margin
            else "low"
            if profile["positive_rate"] < satisfaction_centre - satisfaction_margin
            else "mid"
        )
        profile["label"], profile["meaning"] = label_map[(engagement, satisfaction)]
        labelled.append(profile)

    duplicate_labels = Counter(profile["label"] for profile in labelled)
    for profile in labelled:
        if duplicate_labels[profile["label"]] > 1:
            breadth = "Broad-interest" if profile["genre_diversity"] >= 4 else "Focused-interest"
            profile["label"] = f"{breadth} {profile['label'].lower()}"
    return profiles


def engagement_satisfaction_context(data_sources):
    """Build a fixed four-quadrant business segmentation from retained reviews."""
    if isinstance(data_sources, str):
        data_sources = (data_sources,)
    player_rows = []
    aggregates = (
        PlayerGameInteraction.objects.filter(
            player__data_source__in=data_sources,
            event_type=PlayerGameInteraction.EventType.REVIEW,
        )
        .values("player_id")
        .annotate(
            total_playtime=Sum("playtime_minutes"),
            positive_reviews=Count("id", filter=Q(is_recommended=True)),
            decisive_reviews=Count("id", filter=Q(is_recommended__isnull=False)),
        )
        .filter(decisive_reviews__gt=0)
    )
    for row in aggregates:
        player_rows.append(
            {
                "player_id": row["player_id"],
                "hours": float(row["total_playtime"] or 0) / 60,
                "positive_rate": percent(
                    row["positive_reviews"], row["decisive_reviews"]
                ),
            }
        )

    playtime_threshold = median(row["hours"] for row in player_rows) if player_rows else 0
    satisfaction_threshold = (
        median(row["positive_rate"] for row in player_rows) if player_rows else 0
    )
    definitions = [
        (
            "satisfied_casuals",
            "Satisfied casuals",
            False,
            True,
            "Lower playtime with stronger positive sentiment.",
        ),
        (
            "loyal_enthusiasts",
            "Loyal enthusiasts",
            True,
            True,
            "Higher playtime with stronger positive sentiment.",
        ),
        (
            "low_engagement_critics",
            "Low-engagement critics",
            False,
            False,
            "Lower playtime with weaker positive sentiment.",
        ),
        (
            "engaged_critics",
            "Engaged critics",
            True,
            False,
            "Higher playtime with weaker positive sentiment.",
        ),
    ]
    buckets = {key: [] for key, *_ in definitions}
    for row in player_rows:
        high_engagement = row["hours"] >= playtime_threshold
        high_satisfaction = row["positive_rate"] >= satisfaction_threshold
        key = next(
            key
            for key, _, expected_engagement, expected_satisfaction, _ in definitions
            if high_engagement == expected_engagement
            and high_satisfaction == expected_satisfaction
        )
        buckets[key].append(row)

    quadrants = []
    for key, label, high_engagement, high_satisfaction, description in definitions:
        members = buckets[key]
        size = len(members)
        quadrants.append(
            {
                "key": key,
                "label": label,
                "description": description,
                "size": size,
                "share": percent(size, len(player_rows)),
                "average_hours": (
                    sum(row["hours"] for row in members) / size if size else 0
                ),
                "average_positive_rate": (
                    sum(row["positive_rate"] for row in members) / size if size else 0
                ),
                "engagement": "High playtime" if high_engagement else "Lower playtime",
                "satisfaction": (
                    "Higher positive rate" if high_satisfaction else "Lower positive rate"
                ),
            }
        )
    return {
        "quadrants": quadrants,
        "player_count": len(player_rows),
        "playtime_threshold": playtime_threshold,
        "satisfaction_threshold": satisfaction_threshold,
    }


def ml_interpretation_context(runs):
    """Translate stored ML metrics into comparable results and plain-language notes."""
    method_details = {
        "global_popularity": (
            "Global popularity",
            "Non-personalised baseline",
            "Ranks games by earlier positive interactions across all players.",
        ),
        "genre_overlap": (
            "Genre overlap",
            "Personalised baseline",
            "Ranks unseen games by shared genres from earlier positive reviews.",
        ),
        "content_v2": (
            "Content V2",
            "Research candidate",
            "Uses recency-weighted TF-IDF genres and categories with release and platform compatibility.",
        ),
    }
    recommendation_runs = {
        run.method_name: run
        for run in runs
        if run.task_type == "recommendation_evaluation"
    }
    comparison_rows = []
    metric_k = None
    for run in recommendation_runs.values():
        available_ks = [
            int(key.rsplit("_", 1)[1])
            for key in run.metrics
            if key.startswith("hit_rate_at_") and key.rsplit("_", 1)[1].isdigit()
        ]
        if available_ks:
            metric_k = max(metric_k or 0, max(available_ks))

    if metric_k:
        for method_name in ["global_popularity", "genre_overlap", "content_v2"]:
            run = recommendation_runs.get(method_name)
            if not run:
                continue
            label, role, description = method_details[method_name]
            hit_rate = float(run.metrics.get(f"hit_rate_at_{metric_k}", 0)) * 100
            coverage = float(run.metrics.get("catalogue_coverage_at_max_k", 0)) * 100
            catalogue_size = int(run.metrics.get("catalogue_size") or Game.objects.count())
            comparison_rows.append(
                {
                    "method_name": method_name,
                    "label": label,
                    "role": role,
                    "description": description,
                    "hit_rate": hit_rate,
                    "hit_count": round((hit_rate / 100) * run.sample_size),
                    "ndcg": float(run.metrics.get(f"ndcg_at_{metric_k}", 0)),
                    "mrr": float(run.metrics.get("mrr", 0)),
                    "coverage": coverage,
                    "coverage_count": round((coverage / 100) * catalogue_size),
                    "catalogue_size": catalogue_size,
                    "sample_size": run.sample_size,
                    "data_version": run.data_version,
                    "reference_date": run.reference_date,
                }
            )

    best_row = max(comparison_rows, key=lambda row: row["hit_rate"], default=None)
    diversity_row = max(comparison_rows, key=lambda row: row["coverage"], default=None)
    for row in comparison_rows:
        row["is_best"] = row is best_row
        row["is_diversity_best"] = row is diversity_row
        # Percentage bars use a true 0-100 scale; relative scaling would exaggerate small rates.
        row["hit_bar_width"] = min(100, max(0, row["hit_rate"]))
        row["coverage_bar_width"] = min(100, max(0, row["coverage"]))

    content_v2_row = next(
        (row for row in comparison_rows if row["method_name"] == "content_v2"),
        None,
    )
    popularity_row = next(
        (row for row in comparison_rows if row["method_name"] == "global_popularity"),
        None,
    )
    recommendation_summary = None
    if best_row:
        recommendation_summary = {
            "best_label": best_row["label"],
            "best_hit_rate": best_row["hit_rate"],
            "best_hit_count": best_row["hit_count"],
            "metric_k": metric_k,
            "eligible_players": best_row["sample_size"],
            "diversity_label": diversity_row["label"] if diversity_row else None,
            "diversity_coverage": diversity_row["coverage"] if diversity_row else 0,
            "diversity_count": diversity_row["coverage_count"] if diversity_row else 0,
            "catalogue_size": best_row["catalogue_size"],
            "personalisation_improved": (
                best_row["method_name"] != "global_popularity"
                and (not popularity_row or best_row["hit_rate"] > popularity_row["hit_rate"])
            ),
            "readiness": "Not ready for deployment",
            "verdict": "Baseline currently leads",
            "tone": "warning",
            "message": (
                f"{best_row['label']} retrieved the withheld game for {best_row['hit_count']} "
                f"of {best_row['sample_size']} eligible players ({best_row['hit_rate']:.2f}%) "
                f"in the top {metric_k}."
            ),
            "decision": (
                "Keep global popularity as the comparison benchmark, but do not treat it "
                "as a production-quality recommender."
            ),
            "evidence_boundary": (
                "This is an offline replay of review events. It does not measure clicks, "
                "purchases, satisfaction or causal business impact."
            ),
            "next_actions": [
                "Refresh the interaction evidence with a newer reviewed source before treating the offline result as current.",
                "Collect first-party clicks, detail views, favourites and dismissals from distinct local users.",
                "Run Content V2 in shadow mode, then compare online engagement against the popularity baseline.",
            ],
        }
        candidate_row = content_v2_row
        if candidate_row and popularity_row:
            difference = candidate_row["hit_rate"] - popularity_row["hit_rate"]
            recommendation_summary["candidate_difference"] = difference
            if difference > 0:
                recommendation_summary.update(
                    verdict="Candidate beats baseline",
                    tone="success",
                    readiness="Offline improvement found; online validation still required",
                    message=(
                        f"{candidate_row['label']} leads global popularity by {difference:.2f} "
                        f"percentage points at Top-{metric_k}, but must pass shadow and online validation."
                    ),
                    decision=(
                        f"Promote {candidate_row['label']} to the next validation stage, but keep the "
                        "popularity baseline and do not deploy from offline evidence alone."
                    ),
                )
            else:
                recommendation_summary["message"] += (
                    f" {candidate_row['label']} trails it by {abs(difference):.2f} percentage points, "
                    "so the current personalisation approach is not yet validated."
                )

    cluster_run = next(
        (run for run in runs if run.task_type == "player_clustering"),
        None,
    )
    clustering_summary = None
    if cluster_run:
        silhouette = float(cluster_run.metrics.get("silhouette_score", 0))
        stability = float(cluster_run.metrics.get("stability_ari_mean", 0))
        smallest_share = float(cluster_run.metrics.get("smallest_cluster_share", 0)) * 100
        if silhouette >= 0.5:
            separation_label = "Strong separation"
        elif silhouette >= 0.25:
            separation_label = "Moderate separation"
        else:
            separation_label = "Weak separation"
        if stability >= 0.9:
            stability_label = "High repeatability"
        elif stability >= 0.75:
            stability_label = "Moderate repeatability"
        else:
            stability_label = "Low repeatability"
        cluster_sizes = cluster_run.parameters.get("cluster_sizes", {})
        ordered_cluster_sizes = [cluster_sizes[key] for key in sorted(cluster_sizes)]
        smallest_cluster_size = min(ordered_cluster_sizes, default=0)
        cluster_profiles = []
        cluster_centres = cluster_run.parameters.get("cluster_centres", [])
        for cluster_id, centre in enumerate(cluster_centres):
            feature_values = dict(zip(cluster_run.feature_names, centre))
            required_features = {
                "log_total_playtime",
                "log_review_count",
                "positive_rate",
                "genre_diversity",
                "days_since_last_active",
            }
            if not required_features.issubset(feature_values):
                continue
            size = int(cluster_sizes.get(str(cluster_id), 0))
            share = percent(size, cluster_run.sample_size)
            total_hours = math.expm1(float(feature_values["log_total_playtime"])) / 60
            review_count = math.expm1(float(feature_values["log_review_count"]))
            positive_rate = float(feature_values["positive_rate"]) * 100
            genre_diversity = float(feature_values["genre_diversity"])
            inactive_days = max(0, round(float(feature_values["days_since_last_active"])))
            if share < 2:
                label = "Small recent high-activity group"
                meaning = "A very small group with unusually recent and intensive activity; inspect as possible outliers."
            elif inactive_days >= 180 and total_hours < 5:
                label = "Older low-playtime reviewers"
                meaning = "Review evidence exists, but recorded playtime is low and the last activity is comparatively old."
            elif genre_diversity >= 5:
                label = "Broad-interest players"
                meaning = "A descriptive group whose activity is spread across many game genres."
            else:
                label = "Focused-interest players"
                meaning = "A descriptive group whose activity covers a narrower range of genres."
            cluster_profiles.append(
                {
                    "cluster_id": cluster_id,
                    "label": label,
                    "meaning": meaning,
                    "size": size,
                    "share": share,
                    "total_hours": total_hours,
                    "review_count": review_count,
                    "positive_rate": positive_rate,
                    "genre_diversity": genre_diversity,
                    "inactive_days": inactive_days,
                }
            )
        assign_cluster_profile_labels(cluster_profiles)
        clustering_summary = {
            "selected_k": cluster_run.metrics.get("selected_k"),
            "silhouette": silhouette,
            "separation_label": separation_label,
            "stability": stability,
            "stability_label": stability_label,
            "smallest_share": smallest_share,
            "cluster_sizes": ordered_cluster_sizes,
            "profiles": cluster_profiles,
            "smallest_cluster_size": smallest_cluster_size,
            "sample_size": cluster_run.sample_size,
            "readiness": "Exploratory only",
            "decision": (
                "Do not turn these clusters into named player personas yet. Inspect the "
                "smallest group and test whether the result survives outlier treatment."
            ),
            "next_action": (
                "Compare K=2 with K=3 after winsorising extreme activity values or using "
                "RobustScaler, then review cluster centres in the original units."
            ),
            "warning": (
                "The smallest cluster is below 2% of players and may represent outliers. "
                "Treat the clusters as exploratory groups, not fixed personas."
                if smallest_share < 2
                else "Cluster sizes are large enough for descriptive follow-up."
            ),
            "warning_tone": "warning" if smallest_share < 2 else "success",
        }

    return {
        "recommendation_comparison": comparison_rows,
        "recommendation_summary": recommendation_summary,
        "clustering_summary": clustering_summary,
    }


def relative_time_label(value, reference=None):
    """Format a timestamp as a compact age relative to the dataset clock."""
    if not value:
        return "No activity"

    reference = reference or timezone.now()
    # Normalising both values avoids mixing imported UTC timestamps with local values.
    if timezone.is_naive(value):
        value = timezone.make_aware(value, timezone.get_current_timezone())
    if timezone.is_naive(reference):
        reference = timezone.make_aware(reference, timezone.get_current_timezone())

    delta = reference - value
    total_minutes = max(1, int(delta.total_seconds() // 60))
    if total_minutes < 60:
        return f"{total_minutes}m ago"

    total_hours = total_minutes // 60
    if total_hours < 24:
        return f"{total_hours}h ago"

    total_days = total_hours // 24
    if total_days < 30:
        return f"{total_days}d ago"

    total_months = total_days // 30
    return f"{total_months}mo ago"


def player_initials(name):
    """Build a two-letter fallback label for profile avatars."""
    parts = [part for part in name.split() if part]
    initials = "".join(part[0] for part in parts[:2]).upper()
    return initials or "P"


def get_current_player(request):
    """Return the signed-in user's profile without allowing cross-player lookup."""
    try:
        return request.user.player_profile
    except PlayerProfile.DoesNotExist as exc:
        raise PermissionDenied("This account does not have a player profile.") from exc


def dataset_reference_at():
    """Use the latest system-user interaction as the analytical reference time."""
    latest_interaction = (
        PlayerGameInteraction.objects.order_by("-occurred_at")
        .values_list("occurred_at", flat=True)
        .first()
    )
    # Generated cohorts use fixed event dates, so model cut-offs must follow the cohort
    # rather than the wall clock or every generated player would appear inactive.
    return latest_interaction or timezone.now()


def current_recommendations(player, *, limit=None, game_ids=None):
    """Return one current candidate ranking per game from the delivery ledger."""
    current_preferences = latest_explicit_preferences(player)
    dismissed_game_ids = {
        game_id
        for game_id, event in current_preferences.items()
        if event.event_type == RecommendationEvent.EventType.DISMISS
    }
    queryset = (
        RecommendationDelivery.objects.filter(player=player, is_shadow=False)
        .exclude(model_name="catalogue_recommendation_mix")
        .exclude(game_id__in=dismissed_game_ids)
        .select_related("game", "game__steam_review_summary")
        .order_by("-served_at", "rank_position", "id")
    )
    if game_ids is not None:
        queryset = queryset.filter(game_id__in=game_ids)
    recommendations = []
    seen_games = set()
    for recommendation in queryset:
        if recommendation.game_id in seen_games:
            continue
        recommendation.match_score = recommendation.score
        recommendation.generated_at = recommendation.served_at
        recommendations.append(recommendation)
        seen_games.add(recommendation.game_id)
        if limit and len(recommendations) >= limit:
            break
    recommendations.sort(key=lambda row: (row.rank_position, -float(row.score)))
    if recommendations:
        return recommendations

    # New accounts have no trained history. Declared preferences and current
    # Steam aggregates provide a deterministic, explainable cold-start ranking.
    genre_preferences = set(player.declared_genres or player.preferred_genres or [])
    favourite_genre_lists = PlayerGameInteraction.objects.filter(
        player=player,
        event_type=PlayerGameInteraction.EventType.FAVOURITE,
    ).values_list("game__genres", flat=True)
    for genres in favourite_genre_lists:
        genre_preferences.update(genres or [])
    fallback_games = Game.objects.select_related("steam_review_summary")
    if game_ids is not None:
        fallback_games = fallback_games.filter(id__in=game_ids)
    reviewed_game_ids = GameReview.objects.filter(user=player.user).values_list(
        "game_id", flat=True
    )
    fallback_rows = []
    for game in fallback_games.exclude(id__in=reviewed_game_ids).exclude(
        id__in=dismissed_game_ids
    ):
        overlap = len(genre_preferences.intersection(game.genres or []))
        summary = game.live_review_summary
        positive = float(summary.positive_percentage or 0) if summary else 0
        sample = summary.total_reviews if summary else 0
        if genre_preferences and not overlap:
            continue
        score = overlap * 100 + positive + min(math.log10(sample + 1) * 5, 30)
        fallback_rows.append((score, game, overlap, positive))
    fallback_rows.sort(key=lambda row: (-row[0], row[1].title.casefold()))
    fallback_limit = limit or 30
    for rank, (score, game, overlap, positive) in enumerate(
        fallback_rows[:fallback_limit], start=1
    ):
        reason = (
            f"Matches {overlap} selected genre{'s' if overlap != 1 else ''}; "
            f"Steam positive rate {positive:.1f}%."
            if genre_preferences
            else f"Popular catalogue fallback; Steam positive rate {positive:.1f}%."
        )
        recommendations.append(
            SimpleNamespace(
                game=game,
                game_id=game.id,
                rank_position=rank,
                score=Decimal(str(round(score, 4))),
                match_score=f"{min(99, round(score / max(1, overlap or 1)))}%",
                reason=reason,
                generated_at=timezone.now(),
            )
        )
    return recommendations


def steam_review_freshness():
    """Summarise Steam cache age without turning staleness into an outage."""
    latest_at = SteamReviewSummary.objects.order_by("-fetched_at").values_list(
        "fetched_at", flat=True
    ).first()
    cutoff = timezone.now() - timedelta(hours=settings.STEAM_REVIEW_MAX_AGE_HOURS)
    total = SteamReviewSummary.objects.count()
    stale = SteamReviewSummary.objects.filter(fetched_at__lt=cutoff).count()
    age_hours = None
    if latest_at:
        age_hours = round((timezone.now() - latest_at).total_seconds() / 3600, 1)
    return {
        "latest_at": latest_at,
        "age_hours": age_hours,
        "total": total,
        "stale": stale,
        "fresh": max(0, total - stale),
        "max_age_hours": settings.STEAM_REVIEW_MAX_AGE_HOURS,
        "status": "current" if total and stale == 0 else "attention",
    }


def inactivity_summary(player, reference_at=None):
    """Derive a display-only inactivity status from the profile's activity date."""
    reference_at = reference_at or timezone.now()
    if player.last_active_at is None:
        return None
    days = max(0, (reference_at.date() - player.last_active_at.date()).days)
    if days <= 7:
        level, score = "low", min(25, days * 3)
    elif days <= 29:
        level, score = "medium", min(69, 25 + (days - 7) * 2)
    else:
        level, score = "high", min(100, 70 + (days - 30))
    return SimpleNamespace(
        risk_level=level,
        risk_score=round(score, 1),
        get_risk_level_display=level.title(),
        explanation=[f"{days} days since the latest recorded activity"],
        player=player,
        inactivity_days=days,
    )


def aggregated_trends_context(player=None):
    """Build shared, aggregate-only trend data for player and staff pages."""
    reference_date = dataset_reference_at().date()
    thirty_days_ago = reference_date - timedelta(days=30)
    recent_reviews = PlayerGameInteraction.objects.filter(
        event_type=PlayerGameInteraction.EventType.REVIEW,
        occurred_at__date__gte=thirty_days_ago,
    )
    hot_games = list(
        recent_reviews.values("game__title")
        .annotate(
            review_activity_records=Count("id"),
            reviewer_day_signals=Count("player_id", distinct=True),
            total_playtime=Sum("playtime_minutes"),
        )
        .order_by("-review_activity_records", "game__title")[:10]
    )
    for row in hot_games:
        row["popularity"] = row["review_activity_records"] + row["reviewer_day_signals"] * 2

    genre_totals = Counter()
    genre_players = {}
    for interaction in recent_reviews.select_related("game").only("player_id", "game__genres"):
        for genre in interaction.game.genres or []:
            genre_totals[genre] += 1
            genre_players.setdefault(genre, set()).add(interaction.player_id)
    genre_trends = [
        {
            "genre": genre,
            "review_activity_records": total,
            "reviewer_day_signals": len(genre_players[genre]),
            "popularity": total + len(genre_players[genre]) * 2,
        }
        for genre, total in genre_totals.most_common(10)
    ]

    current_review_games = list(
        Game.objects.select_related("steam_review_summary")
        .filter(steam_review_summary__total_reviews__gt=0)
    )
    for game in current_review_games:
        summary = game.live_review_summary
        game.review_confidence_score = wilson_lower_bound(
            summary.total_positive,
            summary.total_reviews,
        )
    top_rated_games = sorted(
        current_review_games,
        key=lambda game: (
            -game.review_confidence_score,
            -game.live_review_summary.total_reviews,
            game.title.casefold(),
        ),
    )[:10]

    similar_player_games = []
    if player and player.segment != PlayerProfile.Segment.UNKNOWN:
        # Only aggregate recommendation counts are exposed; other players remain hidden.
        similar_player_games = (
            Game.objects.filter(
                recommendation_deliveries__player__segment=player.segment,
                recommendation_deliveries__is_shadow=False,
            )
            .exclude(recommendation_deliveries__player=player)
            .values("title")
            .annotate(recommendation_count=Count("recommendation_deliveries"))
            .order_by("-recommendation_count", "title")[:10]
        )

    return {
        "hot_games": hot_games,
        "genre_trends": genre_trends,
        "top_rated_games": top_rated_games,
        "similar_player_games": similar_player_games,
        "reference_date": reference_date,
    }


def home(request):
    """Route visitors to the landing page or their role-specific home page."""
    if not request.user.is_authenticated:
        public_games = Game.objects.select_related("steam_review_summary")
        featured_games = list(
            public_games.filter(steam_review_summary__total_reviews__gt=0)
            .order_by("-steam_review_summary__total_reviews", "title")[:6]
        )
        genre_counts = Counter(
            genre
            for genres in public_games.values_list("genres", flat=True)
            for genre in set(genres or [])
            if genre
        )
        genre_portals = [
            {"name": genre, "games": games}
            for genre, games in genre_counts.most_common(6)
        ]
        steam_totals = SteamReviewSummary.objects.aggregate(
            reviews=Sum("total_reviews"),
            positive=Sum("total_positive"),
        )
        return render(
            request,
            "analytics/public/landing.html",
            {
                "featured_games": featured_games,
                "genre_portals": genre_portals,
                "public_game_count": public_games.count(),
                "public_synced_count": SteamReviewSummary.objects.count(),
                "public_review_count": steam_totals["reviews"] or 0,
                "public_positive_rate": percent(
                    steam_totals["positive"], steam_totals["reviews"]
                ),
            },
        )
    if request.user.is_staff:
        return redirect("admin_overview")
    return redirect("player_home")


def health(request):
    """Return a minimal readiness response after verifying the database connection."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
        cursor.fetchone()
    return JsonResponse({"status": "ok", "steam_reviews": steam_review_freshness()})


def register(request):
    """Create a normal player account without granting staff permissions."""
    if request.user.is_authenticated:
        return redirect("home")
    if request.method == "POST":
        form = PlayerRegistrationForm(request.POST)
        if form.is_valid():
            with transaction.atomic():
                user = form.save(commit=False)
                user.email = form.cleaned_data["email"]
                user.is_staff = False
                user.is_superuser = False
                user.save()
                PlayerProfile.objects.create(
                    user=user,
                    data_source=PlayerProfile.DataSource.LOCAL,
                    display_name=form.cleaned_data["display_name"].strip(),
                )
            login(request, user)
            messages.success(request, "Your player account is ready.")
            return redirect("player_onboarding")
    else:
        form = PlayerRegistrationForm()
    return render(request, "registration/register.html", {"form": form})


def public_help(request):
    """Render the public explanation of access levels and evidence limits."""
    return render(request, "analytics/public/help.html")


def public_game_explorer(request):
    """Filter a bounded public catalogue without exposing player records."""
    query = request.GET.get("q", "").strip()
    selected_genre = request.GET.get("genre", "").strip()
    max_price_raw = request.GET.get("max_price", "").strip()

    games_qs = Game.objects.select_related("steam_review_summary").order_by(
        "-steam_review_summary__total_reviews",
        "title",
    )
    developer_available = Game.objects.exclude(developer="").exists()
    if query:
        search = Q(title__icontains=query)
        if developer_available:
            search |= Q(developer__icontains=query)
        games_qs = games_qs.filter(search)

    max_price = None
    if max_price_raw:
        try:
            max_price = max(Decimal("0"), Decimal(max_price_raw))
        except (ArithmeticError, ValueError):
            max_price_raw = ""

    # JSON genre arrays are filtered in Python to keep SQLite behaviour predictable.
    candidate_games = list(games_qs[:500])
    if selected_genre:
        candidate_games = [
            game for game in candidate_games if selected_genre in game.genres
        ]
    if max_price is not None:
        candidate_games = [
            game for game in candidate_games if game.is_free or game.price <= max_price
        ]

    genres = sorted(
        {
            genre
            for game_genres in Game.objects.values_list("genres", flat=True)[:2000]
            for genre in (game_genres or [])
        }
    )
    return render(
        request,
        "analytics/public/explore.html",
        {
            "games": candidate_games[:PUBLIC_GAME_LIMIT],
            "genres": genres,
            "query": query,
            "selected_genre": selected_genre,
            "max_price": max_price_raw,
            "developer_available": developer_available,
        },
    )


@login_required
def player_home(request):
    """Render the signed-in player's summary and aggregate platform context."""
    player = get_current_player(request)
    player.initials = player_initials(player.display_name)
    player.total_playtime_hours = round((player.total_playtime_minutes or 0) / 60, 1)
    recommendations = current_recommendations(player, limit=5)
    churn_prediction = inactivity_summary(player)

    context = {
        "player": player,
        "recommendations": recommendations,
        "churn_prediction": churn_prediction,
        "onboarding_review_count": GameReview.objects.filter(
            user=request.user,
            is_synthetic=False,
        ).count(),
        **aggregated_trends_context(player),
    }
    return render(request, "analytics/player/home.html", context)


@login_required
def player_onboarding(request):
    """Collect declared tastes and guide a new player towards useful feedback."""
    player = get_current_player(request)
    if request.user.is_staff:
        raise PermissionDenied("Staff accounts do not have player onboarding.")
    if request.method == "POST":
        form = PlayerOnboardingForm(request.POST)
        if form.is_valid():
            player.declared_genres = form.cleaned_data["genres"]
            player.onboarding_completed_at = timezone.now()
            player.save(update_fields=["declared_genres", "onboarding_completed_at"])
            messages.success(request, "Your discovery preferences have been saved.")
            return redirect("player_games")
    else:
        form = PlayerOnboardingForm(initial={"genres": player.declared_genres})
    review_count = GameReview.objects.filter(
        user=request.user,
        is_synthetic=False,
    ).count()
    starter_games = list(
        Game.objects.select_related("steam_review_summary")
        .filter(steam_review_summary__total_reviews__gt=0)
        .order_by("-steam_review_summary__total_reviews", "title")[:12]
    )
    return render(
        request,
        "analytics/player/onboarding.html",
        {
            "player": player,
            "form": form,
            "review_count": review_count,
            "review_target": 5,
            "review_progress": percent(review_count, 5),
            "starter_games": starter_games,
        },
    )


@login_required
def player_games(request):
    """Show the catalogue with personal matches when a player profile exists."""
    player = None
    try:
        player = request.user.player_profile
    except PlayerProfile.DoesNotExist as exc:
        if not request.user.is_staff:
            raise PermissionDenied("This account does not have a player profile.") from exc

    selected_genre = request.GET.get("genre", "").strip()
    if selected_genre not in COMMON_GAME_GENRES:
        selected_genre = ""

    catalogue = Game.objects.select_related("steam_review_summary").order_by(
        "-steam_review_summary__total_reviews",
        "title",
    )
    if selected_genre:
        catalogue = catalogue.filter(genres__icontains=selected_genre)

    paginator = Paginator(catalogue, GAME_CATALOGUE_PAGE_SIZE)
    games = paginator.get_page(request.GET.get("page"))
    recommendations = {}
    if player:
        recommendations = {
            recommendation.game_id: recommendation
            for recommendation in current_recommendations(
                player, game_ids=[game.id for game in games]
            )
        }

    for game in games:
        game.personal_recommendation = recommendations.get(game.id)

    return render(
        request,
        "analytics/player/games.html",
        {
            "player": player,
            "games": games,
            "page_obj": games,
            "paginator": paginator,
            "genre_choices": COMMON_GAME_GENRES,
            "selected_genre": selected_genre,
            "page_numbers": list(
                paginator.get_elided_page_range(
                    games.number,
                    on_each_side=2,
                    on_ends=1,
                )
            ),
            "is_shared_catalogue": request.user.is_staff and player is None,
        },
    )


@login_required
def player_trends(request):
    """Show aggregate market trends alongside the current player's segment."""
    player = get_current_player(request)
    return render(
        request,
        "analytics/player/trends.html",
        {
            "player": player,
            **aggregated_trends_context(player),
        },
    )


@login_required
def player_profile(request):
    """Show the current player's public-facing identity and activity."""
    player = get_current_player(request)
    player.initials = player_initials(player.display_name)
    player.total_playtime_hours = round(player.total_playtime_minutes / 60, 1)
    interactions = PlayerGameInteraction.objects.filter(player=player).select_related("game")[:20]
    churn_prediction = inactivity_summary(player)
    own_activity = (
        PlayerGameInteraction.objects.filter(player=player)
        .annotate(day=TruncDate("occurred_at"))
        .values("day")
        .annotate(
            sessions=Count("id"),
            playtime=Sum("playtime_minutes"),
        )
        .order_by("-day")[:14]
    )

    return render(
        request,
        "analytics/player/profile.html",
        {
            "player": player,
            "interactions": interactions,
            "churn_prediction": churn_prediction,
            "own_activity": own_activity,
        },
    )


@login_required
def player_settings(request):
    """Edit account identity separately from the public profile and analytics."""
    player = get_current_player(request)
    player.initials = player_initials(player.display_name)
    old_avatar_name = player.avatar.name if player.avatar else ""
    if request.method == "POST":
        profile_form = PlayerProfileForm(
            request.POST,
            request.FILES,
            instance=player,
            user=request.user,
        )
        if profile_form.is_valid():
            with transaction.atomic():
                updated_player = profile_form.save()
            if old_avatar_name and old_avatar_name != updated_player.avatar.name:
                updated_player.avatar.storage.delete(old_avatar_name)
            messages.success(request, "Your profile settings have been saved.")
            return redirect("player_settings")
    else:
        profile_form = PlayerProfileForm(instance=player, user=request.user)

    return render(
        request,
        "analytics/player/settings.html",
        {
            "player": player,
            "profile_form": profile_form,
        },
    )


@login_required
def player_recommendations(request):
    """List the current player's stored explainable recommendations."""
    player = get_current_player(request)
    recommendations = current_recommendations(player)
    delivery_by_game = record_visible_impressions(player, recommendations)
    preference_by_game = latest_explicit_preferences(player)
    for recommendation in recommendations:
        recommendation.delivery = delivery_by_game.get(recommendation.game_id)
        recommendation.preference = preference_by_game.get(recommendation.game_id)
    return render(
        request,
        "analytics/player/recommendations.html",
        {
            "player": player,
            "recommendations": recommendations,
        },
    )


@login_required
def player_library(request):
    """Show the player's latest saved and dismissed recommendation choices."""
    player = get_current_player(request)
    selected_status = request.GET.get("status", "saved").strip().lower()
    if selected_status not in {"saved", "dismissed"}:
        selected_status = "saved"

    preferences = latest_explicit_preferences(player)
    saved_items = [
        event
        for event in preferences.values()
        if event.event_type == RecommendationEvent.EventType.FAVOURITE
    ]
    dismissed_items = [
        event
        for event in preferences.values()
        if event.event_type == RecommendationEvent.EventType.DISMISS
    ]
    selected_items = saved_items if selected_status == "saved" else dismissed_items
    paginator = Paginator(selected_items, PLAYER_LIBRARY_PAGE_SIZE)
    page_obj = paginator.get_page(request.GET.get("page"))

    return render(
        request,
        "analytics/player/library.html",
        {
            "player": player,
            "selected_status": selected_status,
            "saved_count": len(saved_items),
            "dismissed_count": len(dismissed_items),
            "items": page_obj,
            "page_obj": page_obj,
            "page_numbers": list(
                paginator.get_elided_page_range(
                    page_obj.number,
                    on_each_side=2,
                    on_ends=1,
                )
            ),
        },
    )


def game_detail(request, game_id):
    """Show public catalogue evidence; restrict personal actions to authenticated players."""
    game = get_object_or_404(
        Game.objects.select_related("steam_review_summary"),
        id=game_id,
    )
    own_review = None
    player = None
    preference_delivery = None
    is_player = request.user.is_authenticated and not request.user.is_staff
    if is_player:
        player = get_current_player(request)
        own_review = GameReview.objects.filter(user=request.user, game=game).first()

        delivery_id = (
            request.POST.get("delivery_id", "").strip()
            if request.method == "POST"
            else request.GET.get("delivery", "").strip()
        )
        try:
            delivery_id = int(delivery_id) if delivery_id else None
        except (TypeError, ValueError):
            delivery_id = None
        if delivery_id:
            preference_delivery = RecommendationDelivery.objects.filter(
                id=delivery_id,
                player=player,
                game=game,
                is_shadow=False,
            ).first()

    if request.method == "POST":
        # Anonymous visitors may inspect public evidence, but every state-changing
        # action requires an authenticated player account.
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if request.user.is_staff:
            raise PermissionDenied("Staff accounts cannot submit game reviews.")
        if request.POST.get("action") == "preference":
            try:
                preference = record_game_preference(
                    player,
                    game,
                    request.POST.get("event_type", ""),
                    delivery=preference_delivery,
                )
            except ValueError as exc:
                raise PermissionDenied("Unsupported game preference event.") from exc
            if preference.event_type == RecommendationEvent.EventType.FAVOURITE:
                messages.success(request, f'"{game.title}" was added to your library.')
            else:
                messages.success(request, f'"{game.title}" was marked not interested.')
            return redirect("game_detail", game_id=game.id)
        if request.POST.get("action") == "delete":
            if own_review:
                delete_local_review(own_review)
                messages.success(request, "Your review has been deleted.")
            return redirect("game_detail", game_id=game.id)
        review_form = GameReviewForm(request.POST, instance=own_review)
        if review_form.is_valid():
            with transaction.atomic():
                review = review_form.save(commit=False)
                review.user = request.user
                review.game = game
                review.save()
                sync_local_review(review)
            messages.success(request, "Your review has been saved.")
            return redirect("game_detail", game_id=game.id)
    else:
        review_form = GameReviewForm(instance=own_review) if is_player else None

    if request.method == "GET" and preference_delivery:
        record_recommendation_feedback(
            player,
            preference_delivery,
            RecommendationEvent.EventType.DETAIL_VIEW,
        )

    current_preference = None
    if player:
        current_preference = latest_explicit_preferences(player).get(game.id)

    # Use one filtered queryset for both the full summary and paginated review list.
    reviews = GameReview.objects.filter(game=game).select_related(
        "user", "user__player_profile"
    )
    if not include_generated_data():
        reviews = reviews.filter(is_synthetic=False)
    review_summary = reviews.aggregate(
        average=Avg("rating"),
        total=Count("id"),
        recommended=Count("id", filter=Q(is_recommended=True)),
        not_recommended=Count("id", filter=Q(is_recommended=False)),
        neutral=Count("id", filter=Q(is_recommended__isnull=True)),
        decisive=Count("id", filter=Q(is_recommended__isnull=False)),
    )
    total_reviews = review_summary["total"] or 0
    review_summary["average"] = (
        round(float(review_summary["average"]), 1)
        if review_summary["average"] is not None
        else None
    )
    review_summary["recommended_percent"] = percent(
        review_summary["recommended"],
        review_summary["decisive"],
    )
    review_paginator = Paginator(reviews, GAME_REVIEW_PAGE_SIZE)
    review_page = review_paginator.get_page(request.GET.get("review_page"))
    review_page_numbers = review_paginator.get_elided_page_range(
        review_page.number,
        on_each_side=2,
        on_ends=1,
    )
    steam_reviews = game.live_review_summary
    steam_review_trend = None
    snapshots = list(game.steam_review_snapshots.order_by("-snapshot_date")[:2])
    if len(snapshots) == 2:
        latest_snapshot, previous_snapshot = snapshots
        positive_change = None
        if (
            latest_snapshot.positive_percentage is not None
            and previous_snapshot.positive_percentage is not None
        ):
            positive_change = round(
                float(
                    latest_snapshot.positive_percentage
                    - previous_snapshot.positive_percentage
                ),
                2,
            )
        steam_review_trend = {
            "positive_change": positive_change,
            "review_change": latest_snapshot.total_reviews - previous_snapshot.total_reviews,
            "days": max((latest_snapshot.snapshot_date - previous_snapshot.snapshot_date).days, 1),
        }

    steam_evidence_strength = "No review evidence"
    steam_reception_interpretation = "No aggregate reception is available yet."
    if steam_reviews:
        if steam_reviews.total_reviews >= 10_000:
            steam_evidence_strength = "Very large review sample"
        elif steam_reviews.total_reviews >= 1_000:
            steam_evidence_strength = "Large review sample"
        elif steam_reviews.total_reviews >= 100:
            steam_evidence_strength = "Moderate review sample"
        elif steam_reviews.total_reviews:
            steam_evidence_strength = "Limited review sample"
        if steam_reviews.positive_percentage is not None:
            positive_percentage = float(steam_reviews.positive_percentage)
            if positive_percentage >= 95:
                steam_reception_interpretation = "Exceptionally strong positive consensus"
            elif positive_percentage >= 80:
                steam_reception_interpretation = "Strong positive consensus"
            elif positive_percentage >= 70:
                steam_reception_interpretation = "Mostly positive reception"
            elif positive_percentage >= 50:
                steam_reception_interpretation = "Mixed-to-positive reception"
            else:
                steam_reception_interpretation = "Predominantly negative reception"
    return render(
        request,
        "analytics/game_detail.html",
        {
            "game": game,
            "reviews": review_page,
            "review_page": review_page,
            "review_paginator": review_paginator,
            "review_page_numbers": review_page_numbers,
            "review_summary": review_summary,
            "review_form": review_form,
            "own_review": own_review,
            "can_review": is_player,
            "can_view_local_community": request.user.is_authenticated,
            "current_preference": current_preference,
            "preference_delivery": preference_delivery,
            "steam_reviews": steam_reviews,
            "steam_reviews_stale": bool(
                steam_reviews
                and steam_reviews.fetched_at
                < timezone.now() - timedelta(hours=settings.STEAM_REVIEW_MAX_AGE_HOURS)
            ),
            "steam_review_trend": steam_review_trend,
            "steam_evidence_strength": steam_evidence_strength,
            "steam_reception_interpretation": steam_reception_interpretation,
        },
    )
@login_required
@require_POST
def recommendation_feedback(request, delivery_id):
    """Record feedback only for a visible recommendation served to this player."""
    player = get_current_player(request)
    delivery = get_object_or_404(
        RecommendationDelivery,
        id=delivery_id,
        player=player,
        is_shadow=False,
    )
    try:
        event = record_recommendation_feedback(
            player,
            delivery,
            request.POST.get("event_type", ""),
        )
    except ValueError as exc:
        raise PermissionDenied("Unsupported recommendation feedback event.") from exc
    if event.event_type == RecommendationEvent.EventType.FAVOURITE:
        messages.success(request, f'"{delivery.game.title}" was added to your library.')
    elif event.event_type == RecommendationEvent.EventType.DISMISS:
        messages.success(request, f'"{delivery.game.title}" was marked not interested.')
    if request.POST.get("return_to") == "library":
        status = "saved" if event.event_type == RecommendationEvent.EventType.FAVOURITE else "dismissed"
        return redirect(f'{reverse("player_library")}?status={status}')
    return redirect("player_recommendations")


@staff_required
def admin_overview(request):
    """Build the staff dashboard from catalogue and player aggregates."""
    system_players = PlayerProfile.objects.filter(
        data_source__in=system_user_sources()
    ).count()
    generated_players = PlayerProfile.objects.filter(
        data_source=PlayerProfile.DataSource.SYNTHETIC_LOCAL
    ).count()
    total_games = Game.objects.count()
    latest_steam_review_at = (
        SteamReviewSummary.objects.order_by("-fetched_at")
        .values_list("fetched_at", flat=True)
        .first()
    )
    reference_at = latest_steam_review_at or dataset_reference_at()
    catalogue_summary = Game.objects.filter(price__gt=0).aggregate(
        average_paid_price=Avg("price"),
    )
    free_games = Game.objects.filter(is_free=True).count()
    rated_games = SteamReviewSummary.objects.filter(total_reviews__gt=0).count()
    steam_review_totals = SteamReviewSummary.objects.aggregate(
        positive=Sum("total_positive"),
        reviews=Sum("total_reviews"),
    )
    steam_positive_rate = percent(
        steam_review_totals["positive"],
        steam_review_totals["reviews"],
    )
    stale_before = timezone.now() - timedelta(
        hours=settings.STEAM_REVIEW_MAX_AGE_HOURS
    )
    stale_steam_games = SteamReviewSummary.objects.filter(fetched_at__lt=stale_before).count()
    zero_review_games = SteamReviewSummary.objects.filter(total_reviews=0).count()
    current_review_games = list(
        SteamReviewSummary.objects.select_related("game").filter(total_reviews__gt=0)
    )
    for item in current_review_games:
        item.confidence_score = wilson_lower_bound(item.total_positive, item.total_reviews)
    top_current_games = sorted(
        current_review_games,
        key=lambda item: (-item.confidence_score, -item.total_reviews, item.game.title.casefold()),
    )[:8]
    genre_counts = Counter(
        genre
        for genres in Game.objects.values_list("genres", flat=True)
        for genre in (genres or [])
        if genre
    )
    genre_chart = scaled_rows(
        [
            {"genre": genre, "total": total}
            for genre, total in genre_counts.most_common(10)
        ],
        "total",
    )
    preference_genre_counts = Counter(
        genre
        for preferred_genres in PlayerProfile.objects.filter(
            data_source__in=system_user_sources()
        ).values_list("preferred_genres", flat=True)
        for genre in set(preferred_genres or [])
        if genre
    )
    preference_genre_chart = scaled_rows(
        [
            {"genre": genre, "total": total}
            for genre, total in preference_genre_counts.most_common(10)
        ],
        "total",
    )
    top_genre, top_genre_count = (
        genre_counts.most_common(1)[0] if genre_counts else ("N/A", 0)
    )

    steam_genres = {}
    for item in current_review_games:
        for genre in set(item.game.genres or []):
            bucket = steam_genres.setdefault(
                genre,
                {"genre": genre, "games": 0, "positive": 0, "reviews": 0},
            )
            bucket["games"] += 1
            bucket["positive"] += item.total_positive
            bucket["reviews"] += item.total_reviews
    steam_genre_rows = []
    for bucket in steam_genres.values():
        bucket["positive_rate"] = percent(bucket["positive"], bucket["reviews"])
        bucket["coverage"] = percent(bucket["games"], genre_counts.get(bucket["genre"], 0))
        steam_genre_rows.append(bucket)
    steam_genre_rows = sorted(
        steam_genre_rows,
        key=lambda row: (-row["reviews"], row["genre"]),
    )[:8]
    steam_genre_rows = scaled_rows(steam_genre_rows, "reviews")

    system_reviews = GameReview.objects.filter(
        user__player_profile__data_source__in=system_user_sources(),
    )
    if not include_generated_data():
        system_reviews = system_reviews.filter(is_synthetic=False)
    system_review_summary = system_reviews.aggregate(
        total=Count("id"),
        recommended=Count("id", filter=Q(is_recommended=True)),
        not_recommended=Count("id", filter=Q(is_recommended=False)),
        neutral=Count("id", filter=Q(is_recommended__isnull=True)),
    )
    system_review_summary["positive_rate"] = percent(
        system_review_summary["recommended"],
        (system_review_summary["recommended"] or 0)
        + (system_review_summary["not_recommended"] or 0),
    )
    system_events = RecommendationEvent.objects.filter(
        player__data_source__in=system_user_sources()
    )
    if not include_generated_data():
        system_events = system_events.exclude(model_name="demo_hybrid_v1")
    local_event_rows = chart_rows(
        system_events.values("event_type")
        .annotate(total=Count("id"))
        .order_by("event_type"),
        total=system_events.count(),
    )
    local_comparison_rows = list(
        system_reviews.values("game_id", "game__title")
        .annotate(
            total=Count("id"),
            recommended=Count("id", filter=Q(is_recommended=True)),
            decisive=Count("id", filter=Q(is_recommended__isnull=False)),
        )
        .order_by("-total", "game__title")[:8]
    )
    steam_by_game = {
        row.game_id: row
        for row in SteamReviewSummary.objects.filter(
            game_id__in=[item["game_id"] for item in local_comparison_rows]
        )
    }
    for row in local_comparison_rows:
        row["local_positive_rate"] = percent(row["recommended"], row["decisive"])
        row["steam"] = steam_by_game.get(row["game_id"])

    return render(
        request,
        "analytics/admin/overview.html",
        {
            "system_players": system_players,
            "generated_players": generated_players,
            "total_games": total_games,
            "average_paid_price": round(float(catalogue_summary["average_paid_price"] or 0), 2),
            "rated_games": rated_games,
            "rating_coverage": (
                round((rated_games / total_games) * 100, 2) if total_games else 0
            ),
            "steam_positive_rate": steam_positive_rate,
            "steam_review_total": steam_review_totals["reviews"] or 0,
            "latest_steam_review_at": latest_steam_review_at,
            "stale_steam_games": stale_steam_games,
            "zero_review_games": zero_review_games,
            "top_current_games": top_current_games,
            "steam_genre_rows": steam_genre_rows,
            "free_games": free_games,
            "free_game_share": percent(free_games, total_games),
            "top_genre": top_genre,
            "top_genre_count": top_genre_count,
            "genre_chart": genre_chart,
            "preference_genre_chart": preference_genre_chart,
            "system_review_summary": system_review_summary,
            "system_event_count": system_events.count(),
            "local_event_rows": local_event_rows,
            "local_comparison_rows": local_comparison_rows,
            "reference_at": reference_at,
        },
    )


@staff_required
def concept_positioning(request):
    """Rank comparable games using the documented similarity components."""
    values = request.POST if request.method == "POST" else request.GET
    concept_name = values.get("name", "").strip()
    genre_text = values.get("genres", "").strip()
    category_text = values.get("categories", "").strip()
    price_text = values.get("price", "").strip()
    target_platform = values.get("platform", "").strip()
    notes = values.get("notes", "").strip()
    input_genres = [item.strip() for item in genre_text.split(",") if item.strip()]
    input_categories = [item.strip() for item in category_text.split(",") if item.strip()]
    target_price, input_error = None, ""
    comparisons, summary, saved_project = [], None, None

    if price_text:
        try:
            target_price = max(Decimal("0"), Decimal(price_text))
        except (ArithmeticError, ValueError):
            input_error = "Enter a valid non-negative target price."
    if target_platform not in {"", "windows", "mac", "linux"}:
        input_error = "Select a supported target platform."

    if input_genres and not input_error:
        games = list(Game.objects.select_related("steam_review_summary").order_by("title"))
        requested_genres = {item.casefold() for item in input_genres}
        requested_categories = {item.casefold() for item in input_categories}
        matches = []
        for game in games:
            # The score combines interpretable contributions rather than fitted weights.
            game_genres = {item.casefold() for item in (game.genres or [])}
            genre_overlap = requested_genres & game_genres
            if not genre_overlap:
                continue
            # Jaccard overlap avoids favouring games merely because they have many labels.
            genre_weight = 65 if requested_categories else 80
            genre_score = len(genre_overlap) / max(1, len(requested_genres | game_genres)) * genre_weight
            game_categories = {item.casefold() for item in (game.categories or [])}
            category_overlap = requested_categories & game_categories
            category_score = (len(category_overlap) / max(1, len(requested_categories | game_categories)) * 15) if requested_categories else 0
            price_score = 0
            if target_price is not None:
                game_price = Decimal("0") if game.is_free else game.price
                # The GBP 10 floor prevents small target prices from magnifying tiny gaps.
                price_score = max(0, 15 * (1 - float(abs(game_price - target_price) / max(target_price, Decimal("10")))))
            platform_score = 5 if target_platform and getattr(game, f"supports_{target_platform}", False) else 0
            score = round(genre_score + category_score + price_score + platform_score, 1)
            reasons = [f"Shared genres: {', '.join(sorted(genre_overlap))}"]
            if category_overlap:
                reasons.append(f"Shared categories: {', '.join(sorted(category_overlap))}")
            if target_price is not None:
                game_price = Decimal("0") if game.is_free else game.price
                reasons.append(f"Price distance: GBP {abs(game_price - target_price):.2f}")
            if target_platform:
                reasons.append(f"{target_platform.title()} support: {'yes' if platform_score else 'no'}")
            game.positioning_score = score
            game.positioning_reason = " | ".join(reasons)
            matches.append(game)
        comparisons = sorted(matches, key=lambda game: (-game.positioning_score, game.title.casefold()))[:12]
        if matches:
            prices = [Decimal("0") if game.is_free else game.price for game in matches]
            live_summaries = [game.live_review_summary for game in matches if game.live_review_summary]
            live_review_count = sum(item.total_reviews for item in live_summaries)
            live_positive_count = sum(item.total_positive for item in live_summaries)
            summary = {"match_count": len(matches), "average_price": round(float(sum(prices) / len(prices)), 2), "price_min": round(float(min(prices)), 2), "price_max": round(float(max(prices)), 2), "steam_covered": len(live_summaries), "steam_positive_rate": percent(live_positive_count, live_review_count) if live_review_count else None}

    action = values.get("action")
    # POST requests create a versioned analysis record; saving also stores the brief.
    if request.method == "POST" and action in {"analyse", "save"} and input_genres and not input_error:
        reference_date = timezone.localdate()
        AnalysisRun.objects.create(created_by=request.user, task_type="concept_positioning", method_name="transparent_similarity_baseline", method_version="v3", data_version=f"steam-live-cache-{reference_date.isoformat()}", feature_names=["genres", "categories", "price", "platform"], parameters={"genres": input_genres, "categories": input_categories, "price": price_text, "platform": target_platform}, metrics=summary or {"match_count": 0}, sample_size=summary["match_count"] if summary else 0, reference_date=reference_date)
        if action == "save":
            if not concept_name:
                input_error = "Add a concept name before saving the project."
            else:
                saved_project = ConceptProject.objects.create(owner=request.user, name=concept_name, target_genres=input_genres, target_categories=input_categories, target_price=target_price, target_platform=target_platform, notes=notes, evidence_snapshot_date=reference_date)

    return render(request, "analytics/admin/concept_positioning.html", {"concept_name": concept_name, "genre_text": genre_text, "category_text": category_text, "price_text": price_text, "target_platform": target_platform, "notes": notes, "input_genres": input_genres, "input_categories": input_categories, "target_price": target_price, "comparisons": comparisons, "summary": summary, "input_error": input_error, "saved_project": saved_project, "recent_projects": ConceptProject.objects.filter(owner=request.user)[:6]})


@staff_required
def market_compare(request):
    """Compare up to four staff-selected games using a consistent field set."""
    query = request.GET.get("q", "").strip()
    available = Game.objects.select_related("steam_review_summary").order_by(
        "-steam_review_summary__total_reviews",
        "title",
    )
    developer_available = Game.objects.exclude(developer="").exists()
    if query:
        search = Q(title__icontains=query)
        if developer_available:
            search |= Q(developer__icontains=query)
        available = available.filter(search)
    available_games = list(available[:120])
    selected_ids = []
    for raw_id in request.GET.getlist("game")[:4]:
        try:
            game_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if game_id not in selected_ids:
            selected_ids.append(game_id)
    indexed = {
        game.id: game
        for game in Game.objects.select_related("steam_review_summary").filter(
            id__in=selected_ids
        )
    }
    # Rebuild the list from submitted IDs because SQL does not preserve selection order.
    selected_games = [indexed[game_id] for game_id in selected_ids if game_id in indexed]
    selection_slots = selected_ids + [""] * (4 - len(selected_ids))
    comparison_rows = []
    if selected_games:
        specs = [("Genres", lambda g: ", ".join(g.genres) or "Unclassified"), ("Categories", lambda g: ", ".join(g.categories) or "Not reported"), ("Price", lambda g: "Free" if g.is_free else f"GBP {g.price}"), ("Steam positive", lambda g: f"{g.live_review_summary.positive_percentage}%" if g.live_review_summary and g.live_review_summary.positive_percentage is not None else "N/A"), ("Steam review sample", lambda g: g.live_review_summary.total_reviews if g.live_review_summary else "N/A"), ("Steam evidence fetched", lambda g: timezone.localtime(g.live_review_summary.fetched_at).strftime("%Y-%m-%d %H:%M") if g.live_review_summary else "Not collected"), ("Platforms", lambda g: ", ".join(name for name, supported in (("Windows", g.supports_windows), ("macOS", g.supports_mac), ("Linux", g.supports_linux)) if supported) or "Not reported"), ("Release date", lambda g: g.release_date or "Not reported")]
        if developer_available:
            specs.insert(0, ("Developer", lambda g: g.developer))
        comparison_rows = [{"label": label, "values": [getter(game) for game in selected_games]} for label, getter in specs]
    return render(request, "analytics/admin/market_compare.html", {"available_games": available_games, "selected_games": selected_games, "selection_slots": selection_slots, "comparison_rows": comparison_rows, "query": query, "reference_date": timezone.localdate(), "developer_available": developer_available})


@staff_required
def evidence_quality(request):
    """Report database completeness together with import and analysis provenance."""
    total_games, total_interactions = Game.objects.count(), PlayerGameInteraction.objects.count()
    # Repeated pairs are reported for review, since several genuine reviews may share a game.
    duplicate_pairs = PlayerGameInteraction.objects.values("player_id", "game_id").annotate(total=Count("id")).filter(total__gt=1).count()
    checks = [("Games without current Steam review evidence", Game.objects.filter(steam_review_summary__isnull=True).count(), total_games), ("Games without genres", Game.objects.filter(genres=[]).count(), total_games), ("Games without categories", Game.objects.filter(categories=[]).count(), total_games), ("Games without developer", Game.objects.filter(developer="").count(), total_games), ("Games without stored or fallback cover", Game.objects.filter(cover_image_url="", steam_app_id__isnull=True).count(), total_games), ("Interactions without external review ID", PlayerGameInteraction.objects.filter(external_review_id__isnull=True).count(), total_interactions), ("Repeated player-game pairs", duplicate_pairs, total_interactions)]
    quality_checks = [{"label": label, "count": count, "denominator": denominator, "percent": percent(count, denominator)} for label, count, denominator in checks]
    steam_summaries = SteamReviewSummary.objects.count()
    return render(
        request,
        "analytics/admin/evidence_quality.html",
        {
            "quality_checks": quality_checks,
            "total_games": total_games,
            "steam_summaries": steam_summaries,
            "steam_coverage": percent(steam_summaries, total_games),
            "generated_players": PlayerProfile.objects.filter(
                data_source=PlayerProfile.DataSource.SYNTHETIC_LOCAL
            ).count(),
            "observed_local_reviews": GameReview.objects.filter(
                is_synthetic=False
            ).count(),
            "total_interactions": total_interactions,
            "reference_date": timezone.localdate(),
            "latest_import": ImportRun.objects.first(),
            "recent_analyses": AnalysisRun.objects.select_related("created_by")[:10],
            "steam_freshness": steam_review_freshness(),
        },
    )


@staff_required
def admin_players(request):
    """Present a compact, filterable directory of the active analysis cohort."""
    query = request.GET.get("q", "").strip()
    segment = request.GET.get("segment", "").strip()
    sentiment = request.GET.get("sentiment", "").strip()
    sort = request.GET.get("sort", "reviews").strip()
    segment_labels = dict(PlayerProfile.Segment.choices)
    valid_segments = set(segment_labels)
    sort_fields = {
        "reviews": ("-review_count", "display_name"),
        "playtime": ("-total_playtime_minutes", "display_name"),
        "positive": ("-positive_rate", "-review_count", "display_name"),
        "recent": ("-last_active_at", "display_name"),
        "name": ("display_name",),
    }
    if segment not in valid_segments:
        segment = ""
    if sentiment not in {"positive", "mixed", "critical"}:
        sentiment = ""
    if sort not in sort_fields:
        sort = "reviews"

    cohort_players = PlayerProfile.objects.filter(
        data_source__in=system_user_sources()
    ).select_related("user")
    source_player_count = cohort_players.count()
    players_qs = cohort_players
    if segment:
        players_qs = players_qs.filter(segment=segment)
    if sentiment == "positive":
        players_qs = players_qs.filter(positive_rate__gte=70)
    elif sentiment == "mixed":
        players_qs = players_qs.filter(positive_rate__gte=40, positive_rate__lt=70)
    elif sentiment == "critical":
        players_qs = players_qs.filter(positive_rate__lt=40)
    if query:
        players_qs = players_qs.filter(
            Q(display_name__icontains=query)
            | Q(user__username__icontains=query)
            | Q(steam_id__icontains=query)
            | Q(segment__icontains=query)
        )
    players_qs = players_qs.order_by(*sort_fields[sort])

    total_players = players_qs.count()
    summary = players_qs.aggregate(
        reviews=Sum("review_count"),
        average_playtime=Avg("total_playtime_minutes"),
        average_positive=Avg("positive_rate"),
    )
    reference_at = (
        PlayerGameInteraction.objects.filter(
            player__data_source__in=system_user_sources(),
            event_type=PlayerGameInteraction.EventType.REVIEW,
        )
        .order_by("-occurred_at")
        .values_list("occurred_at", flat=True)
        .first()
        or dataset_reference_at()
    )
    recent_player_count = players_qs.filter(
        last_active_at__gte=reference_at - timedelta(days=90)
    ).count()

    paginator = Paginator(players_qs, 25)
    player_page = paginator.get_page(request.GET.get("page"))
    players = list(player_page.object_list)
    for player in players:
        player.initials = player_initials(player.display_name)
        player.playtime_hours = round((player.total_playtime_minutes or 0) / 60)
        player.last_active_label = relative_time_label(player.last_active_at, reference_at)
        player.latest_churn = inactivity_summary(player, reference_at)
        player.risk_level = player.latest_churn.risk_level if player.latest_churn else "low"

    segment_distribution = chart_rows(
        PlayerProfile.objects.filter(
            id__in=players_qs.values("id")
        )
        .values("segment")
        .annotate(total=Count("id"))
        .order_by("segment"),
        total=total_players,
    )
    for row in segment_distribution:
        row["label"] = segment_labels.get(row["segment"], row["segment"].title())

    return render(
        request,
        "analytics/admin/players.html",
        {
            "players": players,
            "player_page": player_page,
            "total_players": total_players,
            "source_player_count": source_player_count,
            "reviews_represented": summary["reviews"] or 0,
            "average_playtime_hours": round(float(summary["average_playtime"] or 0) / 60, 1),
            "average_positive_rate": round(float(summary["average_positive"] or 0), 1),
            "recent_player_count": recent_player_count,
            "segment_distribution": segment_distribution,
            "query": query,
            "segment": segment,
            "sentiment": sentiment,
            "sort": sort,
            "segment_choices": PlayerProfile.Segment.choices,
        },
    )


@staff_required
def admin_player_detail(request, player_id):
    """Show one player's derived profile and evidence to authorised staff."""
    player = get_object_or_404(
        PlayerProfile,
        id=player_id,
        data_source__in=system_user_sources(),
    )
    player.initials = player_initials(player.display_name)
    player.playtime_hours = round((player.total_playtime_minutes or 0) / 60)
    interactions = PlayerGameInteraction.objects.filter(player=player).select_related("game")[:50]
    recommendations = current_recommendations(player, limit=20)
    churn_prediction = inactivity_summary(player, dataset_reference_at())
    activity = (
        PlayerGameInteraction.objects.filter(player=player)
        .annotate(day=TruncDate("occurred_at"))
        .values("day")
        .annotate(sessions=Count("id"), playtime=Sum("playtime_minutes"))
        .order_by("-day")[:10]
    )

    return render(
        request,
        "analytics/admin/player_detail.html",
        {
            "player": player,
            "interactions": interactions,
            "recommendations": recommendations,
            "churn_prediction": churn_prediction,
            "activity": activity,
        },
    )


@staff_required
def admin_churn_dashboard(request):
    """Summarise inactivity and recent behaviour for the active analysis cohort."""
    now = timezone.now()
    system_profiles = list(
        PlayerProfile.objects.filter(
            data_source__in=system_user_sources()
        )
        .select_related("user")
        .annotate(event_count=Count("recommendation_events"))
    )
    inactivity_buckets = [
        {"key": "active", "label": "Active", "description": "0-7 days", "total": 0},
        {"key": "monitor", "label": "Monitor", "description": "8-14 days", "total": 0},
        {"key": "attention", "label": "Needs attention", "description": "15-29 days", "total": 0},
        {"key": "dormant", "label": "Dormant", "description": "30+ days", "total": 0},
        {"key": "unknown", "label": "Unknown", "description": "No activity date", "total": 0},
    ]
    bucket_by_key = {bucket["key"]: bucket for bucket in inactivity_buckets}
    known_inactivity_days = []
    for player in system_profiles:
        if player.last_active_at is None:
            player.inactivity_days = None
            player.inactivity_status = "unknown"
        else:
            player.inactivity_days = max(0, (now - player.last_active_at).days)
            known_inactivity_days.append(player.inactivity_days)
            if player.inactivity_days <= 7:
                player.inactivity_status = "active"
            elif player.inactivity_days <= 14:
                player.inactivity_status = "monitor"
            elif player.inactivity_days <= 29:
                player.inactivity_status = "attention"
            else:
                player.inactivity_status = "dormant"
        bucket_by_key[player.inactivity_status]["total"] += 1

    for bucket in inactivity_buckets:
        bucket["percent"] = percent(bucket["total"], len(system_profiles))
    sorted_days = sorted(known_inactivity_days)
    median_inactivity_days = (
        round((sorted_days[(len(sorted_days) - 1) // 2] + sorted_days[len(sorted_days) // 2]) / 2, 1)
        if sorted_days
        else None
    )
    system_profiles.sort(
        key=lambda player: (
            player.inactivity_days is None,
            -(player.inactivity_days or 0),
            player.display_name.casefold(),
        )
    )
    recent_cutoff = now - timedelta(days=30)
    recent_system_events = RecommendationEvent.objects.filter(
        player__data_source__in=system_user_sources(),
        occurred_at__gte=recent_cutoff,
    )
    if not include_generated_data():
        recent_system_events = recent_system_events.exclude(model_name="demo_hybrid_v1")
    recent_event_rows = chart_rows(
        recent_system_events.values("event_type")
        .annotate(total=Count("id"))
        .order_by("event_type"),
        total=recent_system_events.count(),
    )
    daily_event_counts = {
        row["day"]: row["total"]
        for row in recent_system_events.annotate(day=TruncDate("occurred_at"))
        .values("day")
        .annotate(total=Count("id"))
        .order_by("day")
    }
    daily_event_rows = []
    for index in range(30):
        day = (now - timedelta(days=29 - index)).date()
        daily_event_rows.append(
            {
                "day": day,
                "label": day.strftime("%d %b"),
                "total": daily_event_counts.get(day, 0),
                "show_label": index % 5 == 0 or index == 29,
            }
        )
    daily_event_rows = scaled_rows(daily_event_rows, "total")
    system_reviews = GameReview.objects.filter(
        user__player_profile__data_source__in=system_user_sources(),
    )
    if not include_generated_data():
        system_reviews = system_reviews.filter(is_synthetic=False)
    system_review_summary = system_reviews.aggregate(
        recommended=Count("id", filter=Q(is_recommended=True)),
        not_recommended=Count("id", filter=Q(is_recommended=False)),
        neutral=Count("id", filter=Q(is_recommended__isnull=True)),
    )
    system_positive_rate = percent(
        system_review_summary["recommended"],
        (system_review_summary["recommended"] or 0)
        + (system_review_summary["not_recommended"] or 0),
    )
    review_sentiment_rows = chart_rows(
        [
            {"key": "recommended", "label": "Recommended", "total": system_review_summary["recommended"] or 0},
            {"key": "neutral", "label": "Neutral", "total": system_review_summary["neutral"] or 0},
            {"key": "not_recommended", "label": "Not recommended", "total": system_review_summary["not_recommended"] or 0},
        ]
    )
    # These cumulative stops feed a compact part-to-whole chart.  The row list
    # remains available as the labelled, accessible source of the same values.
    recommended_percent = review_sentiment_rows[0]["percent"]
    neutral_end_percent = min(100, recommended_percent + review_sentiment_rows[1]["percent"])
    review_sentiment_donut = {
        "recommended_percent": recommended_percent,
        "neutral_end_percent": neutral_end_percent,
        "total": sum(row["total"] for row in review_sentiment_rows),
    }
    latest_prediction_run = AnalysisRun.objects.filter(
        task_type="inactivity_risk_prediction", method_name="logistic_regression"
    ).first()
    prediction_rows = []
    prediction_total = 0
    prediction_risk_totals = {}
    if latest_prediction_run:
        prediction_queryset = InactivityPrediction.objects.filter(
            analysis_run=latest_prediction_run
        )
        # The table is intentionally capped for readability, but the chart must
        # retain the denominator of the complete held-out prediction window.
        prediction_total = prediction_queryset.count()
        prediction_risk_totals = {
            row["risk_level"]: row["total"]
            for row in prediction_queryset.values("risk_level").annotate(total=Count("id"))
        }
        prediction_rows = list(prediction_queryset.select_related("player")[:20])
        for prediction in prediction_rows:
            prediction.probability_percent = round(float(prediction.probability) * 100, 1)
    prediction_risk_rows = chart_rows(
        [
            {"key": level, "label": f"{level.title()} risk", "total": prediction_risk_totals.get(level, 0)}
            for level in ("high", "medium", "low")
        ],
        total=prediction_total,
    )
    risk_by_key = {row["key"]: row for row in prediction_risk_rows}
    high_risk_percent = risk_by_key["high"]["percent"]
    risk_donut = {
        "high_percent": high_risk_percent,
        "medium_end_percent": min(100, high_risk_percent + risk_by_key["medium"]["percent"]),
        "total": prediction_total,
    }
    prediction_metric_rows = []
    prediction_quality = {}
    prediction_calibration_rows = []
    prediction_confusion_cells = {}
    if latest_prediction_run:
        metrics = latest_prediction_run.metrics or {}
        prediction_quality = metrics
        prediction_metric_rows = [
            {"label": "ROC-AUC", "value": metrics.get("roc_auc", 0), "percent": round(float(metrics.get("roc_auc", 0)) * 100, 1)},
            {"label": "Average precision", "value": metrics.get("average_precision", 0), "percent": round(float(metrics.get("average_precision", 0)) * 100, 1)},
            {"label": "F1 score", "value": metrics.get("f1", 0), "percent": round(float(metrics.get("f1", 0)) * 100, 1)},
        ]
        # The experiment stores probabilities as fractions for reproducibility.
        # Convert them once here so the template receives presentation-ready values.
        prediction_calibration_rows = [
            {
                "predicted_percent": round(float(row.get("predicted", 0)) * 100, 1),
                "observed_percent": round(float(row.get("observed", 0)) * 100, 1),
            }
            for row in metrics.get("calibration_bins", [])
        ]
        confusion_matrix = metrics.get("confusion_matrix", {})
        prediction_confusion_cells = {
            "true_positive": int(confusion_matrix.get("true_positive", 0)),
            "false_negative": int(confusion_matrix.get("false_negative", 0)),
            "false_positive": int(confusion_matrix.get("false_positive", 0)),
            "true_negative": int(confusion_matrix.get("true_negative", 0)),
        }
    prediction_model_rows = []
    if latest_prediction_run:
        comparison = (latest_prediction_run.metrics or {}).get("model_comparison", {})
        prediction_model_rows = [
            {
                "label": label,
                "f1": round(float(values.get("f1", 0)) * 100, 1),
                # A deterministic rule has no probability ranking, so ROC-AUC
                # is undefined rather than zero. The template renders N/A.
                "has_auc": values.get("roc_auc") is not None,
                "auc": (
                    round(float(values["roc_auc"]) * 100, 1)
                    if values.get("roc_auc") is not None
                    else None
                ),
            }
            for key, label, values in (
                ("rule_baseline", "Inactivity rule", comparison.get("rule_baseline", {})),
                ("calibrated_logistic", "Calibrated logistic", comparison.get("calibrated_logistic", {})),
                ("random_forest", "Random forest", comparison.get("random_forest", {})),
            )
        ]
    return render(
        request,
        "analytics/admin/churn.html",
        {
            "system_profile_count": len(system_profiles),
            "active_system_users": bucket_by_key["active"]["total"],
            "attention_system_users": (
                bucket_by_key["attention"]["total"]
                + bucket_by_key["dormant"]["total"]
            ),
            "median_inactivity_days": median_inactivity_days,
            "system_positive_rate": system_positive_rate,
            "inactivity_buckets": inactivity_buckets,
            "system_profiles": system_profiles[:20],
            "recent_event_rows": recent_event_rows,
            "recent_system_event_count": recent_system_events.count(),
            "daily_event_rows": daily_event_rows,
            "review_sentiment_rows": review_sentiment_rows,
            "review_sentiment_donut": review_sentiment_donut,
            "latest_prediction_run": latest_prediction_run,
            "prediction_rows": prediction_rows,
            "prediction_risk_rows": prediction_risk_rows,
            "risk_donut": risk_donut,
            "prediction_metric_rows": prediction_metric_rows,
            "prediction_model_rows": prediction_model_rows,
            "prediction_quality": prediction_quality,
            "prediction_calibration_rows": prediction_calibration_rows,
            "prediction_confusion_cells": prediction_confusion_cells,
        },
    )


@staff_required
def admin_model_evaluation(request):
    """Display stored evaluation metrics and their supporting metadata."""
    # Versioned runs distinguish trained experiments from operational counters.
    recent_ml_runs = latest_ml_runs_by_method()
    serving_status = recommendation_serving_status()
    ml_context = ml_interpretation_context(recent_ml_runs)
    recommendation_comparison = ml_context["recommendation_comparison"]
    recommendation_summary = ml_context["recommendation_summary"]
    clustering_summary = ml_context["clustering_summary"]
    latest_candidate_run = next(
        (
            run
            for run in recent_ml_runs
            if run.task_type == "recommendation_evaluation"
            and run.method_name == "content_v2"
        ),
        None,
    )
    model_uses_demo_data = bool(
        latest_candidate_run and latest_candidate_run.data_version.startswith("demo-")
    )
    model_profile_sources = (
        (PlayerProfile.DataSource.SYNTHETIC_LOCAL,)
        if model_uses_demo_data
        else tuple(system_user_sources())
    )
    model_cohort_label = "Generated system cohort" if model_uses_demo_data else "Observed system cohort"
    engagement_satisfaction = engagement_satisfaction_context(model_profile_sources)
    latest_stability_run = AnalysisRun.objects.filter(
        task_type="stability_evaluation",
        method_name="multi_seed_scale_validation",
    ).first()
    stability_summary = None
    if latest_stability_run:
        stability_metrics = latest_stability_run.metrics or {}
        overall_stability = stability_metrics.get("overall", {})
        k_distribution = overall_stability.get("k_distribution", {})
        most_common_k, most_common_k_count = (None, 0)
        if k_distribution:
            most_common_k, most_common_k_count = max(
                k_distribution.items(),
                key=lambda row: (row[1], -int(row[0])),
            )
        stability_scale_rows = []
        method_labels = {
            "global_popularity": "Global popularity",
            "genre_overlap": "Genre overlap",
            "content_v2": "Content V2",
        }
        for player_size, values in sorted(
            stability_metrics.get("by_size", {}).items(),
            key=lambda row: int(row[0]),
        ):
            method_rows = []
            for method_name, method_values in values.get("methods", {}).items():
                hit_rate = method_values.get("hit_rate", {})
                coverage = method_values.get("coverage", {})
                method_rows.append(
                    {
                        "name": method_name,
                        "label": method_labels.get(
                            method_name,
                            method_name.replace("_", " ").title(),
                        ),
                        "hit_rate": float(hit_rate.get("mean", 0)) * 100,
                        "hit_stddev": float(hit_rate.get("stddev", 0)) * 100,
                        "ndcg": float(method_values.get("ndcg", {}).get("mean", 0)),
                        "coverage": float(coverage.get("mean", 0)) * 100,
                    }
                )
            for method_row in method_rows:
                method_row["bar_width"] = min(100, max(0, method_row["hit_rate"]))
            scale_k_distribution = [
                {"k": key, "count": count}
                for key, count in values.get("k_distribution", {}).items()
            ]
            stability_scale_rows.append(
                {
                    "player_size": int(player_size),
                    "scenario_count": values.get("scenario_count", 0),
                    "eligible_mean": values.get("eligible_players", {}).get("mean", 0),
                    "content_v2_win_count": values.get("content_v2_win_count", 0),
                    "difference": float(
                        values.get("content_v2_difference_vs_global", {}).get("mean", 0)
                    )
                    * 100,
                    "difference_stddev": float(
                        values.get("content_v2_difference_vs_global", {}).get("stddev", 0)
                    )
                    * 100,
                    "silhouette": values.get("silhouette", {}).get("mean", 0),
                    "stability_ari": values.get("stability_ari", {}).get("mean", 0),
                    "k_distribution": scale_k_distribution,
                    "methods": method_rows,
                }
            )
        stability_summary = {
            "run": latest_stability_run,
            "top_k": stability_metrics.get("top_k", 0),
            "scenario_count": stability_metrics.get("scenario_count", 0),
            "seed_count": stability_metrics.get("seed_count", 0),
            "scale_count": stability_metrics.get("scale_count", 0),
            "content_v2_win_count": overall_stability.get("content_v2_win_count", 0),
            "difference": float(
                overall_stability.get("content_v2_difference_vs_global", {}).get("mean", 0)
            )
            * 100,
            "difference_stddev": float(
                overall_stability.get("content_v2_difference_vs_global", {}).get("stddev", 0)
            )
            * 100,
            "most_common_k": most_common_k,
            "most_common_k_count": most_common_k_count,
            "k_distribution": [
                {"k": key, "count": count}
                for key, count in k_distribution.items()
            ],
            "scale_rows": stability_scale_rows,
        }
    observed_feedback = RecommendationEvent.objects.filter(
        player__data_source__in=system_user_sources()
    )
    if not include_generated_data():
        observed_feedback = observed_feedback.exclude(model_name="demo_hybrid_v1")
    feedback_counts = {
        row["event_type"]: row["total"]
        for row in observed_feedback.values("event_type").annotate(
            total=Count("delivery_id", distinct=True)
        )
    }
    recorded_feedback = [
        {"label": label, "count": feedback_counts.get(event_type, 0)}
        for event_type, label in (
            ("impression", "Impressions"),
            ("click", "Clicks"),
            ("detail_view", "Detail views"),
            ("favourite", "Favourites"),
            ("dismiss", "Not interested"),
        )
        if feedback_counts.get(event_type, 0) > 0
    ]
    recorded_feedback = scaled_rows(recorded_feedback, "count", "bar_width")
    test_feedback_counts = [
        {"event_type": row["event_type"], "label": row["event_type"].replace("_", " ").title(), "count": row["total"]}
        for row in observed_feedback
        .values("event_type")
        .annotate(total=Count("delivery_id", distinct=True))
        .order_by("event_type")
    ]
    test_feedback_counts = scaled_rows(test_feedback_counts, "count", "bar_width")
    evidence_reference_date = (
        latest_candidate_run.reference_date if latest_candidate_run else None
    )
    evidence_age_days = (
        (timezone.localdate() - evidence_reference_date).days
        if evidence_reference_date
        else None
    )
    latest_import = ImportRun.objects.filter(status="succeeded").first()
    cohort_popular_games = list(
        Game.objects.annotate(
            imported_positive_reviews=Count(
                "interactions",
                filter=Q(
                    interactions__event_type=PlayerGameInteraction.EventType.REVIEW,
                    interactions__player__data_source__in=model_profile_sources,
                    interactions__is_recommended=True,
                ),
            )
        )
        .filter(imported_positive_reviews__gt=0)
        .order_by("-imported_positive_reviews", "title")[:8]
    )
    candidate_output_games = []
    candidate_output_players = 0
    candidate_output_game_count = 0
    if latest_candidate_run:
        candidate_deliveries = RecommendationDelivery.objects.filter(
            analysis_run=latest_candidate_run,
            model_name="content_v2",
            is_shadow=True,
        )
        candidate_output_players = candidate_deliveries.values("player_id").distinct().count()
        candidate_output_game_count = candidate_deliveries.values("game_id").distinct().count()
        candidate_output_games = list(
            candidate_deliveries.values("game_id", "game__title", "game__genres")
            .annotate(
                recommended_to=Count("player_id", distinct=True),
                average_rank=Avg("rank_position"),
            )
            .order_by("-recommended_to", "average_rank", "game__title")[:8]
        )
    game_count = Game.objects.count()
    model_profiles = PlayerProfile.objects.filter(data_source__in=model_profile_sources)
    player_count = model_profiles.count()
    data_coverage = {
        "rated_games": Game.objects.filter(average_rating__gt=0).count(),
        "popularity_games": Game.objects.filter(recommendations_total__gt=0).count(),
        "genre_games": Game.objects.exclude(genres=[]).count(),
        "category_games": Game.objects.exclude(categories=[]).count(),
        "recent_playtime_players": model_profiles.filter(recent_playtime_minutes__gt=0).count(),
        "game_count": game_count,
        "player_count": player_count,
    }
    model_freshness = {
        "evidence_reference_date": evidence_reference_date,
        "evidence_age_days": evidence_age_days,
        "is_stale": evidence_age_days is None or evidence_age_days > 365,
        "analysis_created_at": latest_candidate_run.created_at if latest_candidate_run else None,
        "data_version": latest_candidate_run.data_version if latest_candidate_run else "Not recorded",
        "model_version": latest_candidate_run.method_version if latest_candidate_run else "Not recorded",
        "latest_import_at": latest_import.completed_at if latest_import else None,
        "latest_import_source": latest_import.source_name if latest_import else "Not recorded",
    }

    # Commercial reporting keeps market supply, Steam opinion and first-party
    # behaviour separate so that one source cannot be mistaken for another.
    game_genres = {
        row["id"]: row["genres"] or []
        for row in Game.objects.values("id", "genres")
    }
    market_game_counts = Counter()
    market_review_counts = Counter()
    market_positive_counts = Counter()
    market_reviewed_game_counts = Counter()
    steam_summaries = {
        row["game_id"]: row
        for row in SteamReviewSummary.objects.values(
            "game_id", "total_reviews", "total_positive"
        )
    }
    for game_id, genres in game_genres.items():
        review_summary = steam_summaries.get(game_id, {})
        for genre in genres:
            market_game_counts[genre] += 1
            market_review_counts[genre] += review_summary.get("total_reviews", 0) or 0
            market_positive_counts[genre] += review_summary.get("total_positive", 0) or 0
            if review_summary.get("total_reviews", 0):
                market_reviewed_game_counts[genre] += 1

    # Audience interest comes from the profile preference field. Counting every
    # tag on every positively reviewed game makes common multi-tag genres look universal.
    genre_players = {}
    for player_id, preferred_genres in model_profiles.values_list("id", "preferred_genres"):
        for genre in set(preferred_genres or []):
            genre_players.setdefault(genre, set()).add(player_id)

    genre_names = set(market_game_counts) | set(genre_players)
    genre_position_rows = []
    for genre in genre_names:
        audience_players = len(genre_players.get(genre, set()))
        steam_review_total = market_review_counts[genre]
        genre_position_rows.append(
            {
                "genre": genre,
                "audience_players": audience_players,
                "audience_reach": percent(audience_players, player_count),
                "catalogue_games": market_game_counts[genre],
                "steam_reviewed_games": market_reviewed_game_counts[genre],
                "steam_reviews": steam_review_total,
                "steam_positive_rate": percent(
                    market_positive_counts[genre], steam_review_total
                ),
            }
        )
    if genre_position_rows:
        audience_midpoint = median(row["audience_reach"] for row in genre_position_rows)
        supply_midpoint = median(row["catalogue_games"] for row in genre_position_rows)
        max_audience_reach = max(row["audience_reach"] for row in genre_position_rows) or 1
        for row in genre_position_rows:
            strong_interest = row["audience_reach"] >= audience_midpoint
            broad_supply = row["catalogue_games"] >= supply_midpoint
            if not row["audience_players"]:
                row["position"] = "Catalogue supply only"
            elif strong_interest and not broad_supply:
                row["position"] = "High interest / narrower supply"
            elif strong_interest:
                row["position"] = "Broad interest / crowded catalogue"
            elif row["steam_reviews"] >= 100 and row["steam_positive_rate"] >= 80:
                row["position"] = "Quality-led niche"
            else:
                row["position"] = "Focused niche"
            row["audience_bar"] = percent(row["audience_reach"], max_audience_reach)
    genre_position_rows.sort(
        key=lambda row: (
            row["audience_players"], row["steam_reviews"], row["catalogue_games"]
        ),
        reverse=True,
    )
    genre_position_rows = genre_position_rows[:8]

    impressions = feedback_counts.get("impression", 0)
    detail_views = feedback_counts.get("detail_view", 0)
    favourites = feedback_counts.get("favourite", 0)
    dismissals = feedback_counts.get("dismiss", 0)
    discovery_reach = 0
    if stability_summary and stability_summary["scale_rows"]:
        largest_scale = max(
            stability_summary["scale_rows"], key=lambda row: row["player_size"]
        )
        content_row = next(
            (row for row in largest_scale["methods"] if row["name"] == "content_v2"),
            None,
        )
        discovery_reach = content_row["coverage"] if content_row else 0
    if not discovery_reach and recommendation_summary:
        content_row = next(
            (
                row
                for row in recommendation_comparison
                if row["method_name"] == "content_v2"
            ),
            None,
        )
        discovery_reach = content_row["coverage"] if content_row else 0

    stability_win_count = stability_summary["content_v2_win_count"] if stability_summary else 0
    stability_scenarios = stability_summary["scenario_count"] if stability_summary else 0
    stability_win_rate = (
        stability_win_count / stability_scenarios if stability_scenarios else None
    )
    current_methods = {
        row["method_name"]: row for row in recommendation_comparison
    }
    current_best = max(
        recommendation_comparison,
        key=lambda row: row["hit_rate"],
        default=None,
    )
    current_content = current_methods.get("content_v2")
    current_popularity = current_methods.get("global_popularity")
    content_beats_current_baseline = bool(
        current_content
        and current_popularity
        and current_content["hit_rate"] > current_popularity["hit_rate"]
    )
    if current_best is None:
        operating_model = "Recommendation mix"
        operating_message = "Compare content matching and popular games as more usage data becomes available."
    elif (
        current_best["method_name"] == "content_v2"
        and content_beats_current_baseline
        and stability_win_rate is not None
        and stability_win_rate >= 0.6
    ):
        operating_model = "Hybrid discovery"
        operating_message = (
            "Use content matching for broader personalised discovery and retain popular "
            "games for users without enough history."
        )
    elif current_best["method_name"] == "genre_overlap":
        operating_model = "Genre-led discovery"
        operating_message = (
            "Genre matching currently recovers the most held-out positive choices. "
            "Use content matching to widen catalogue reach and popularity for cold-start users."
        )
    elif current_best["method_name"] == "global_popularity":
        operating_model = "Popularity-led discovery"
        operating_message = (
            "Popular games currently recover the most held-out positive choices. "
            "Keep personalisation as a secondary discovery channel until it improves consistently."
        )
    else:
        operating_model = "Balanced discovery"
        operating_message = (
            "Content matching has useful reach, but the current run and multi-run evidence "
            "do not jointly support replacing the other channels."
        )
    top_genre = genre_position_rows[0] if genre_position_rows else None
    opportunity_genre = next(
        (
            row for row in genre_position_rows
            if row["position"] == "High interest / narrower supply"
        ),
        None,
    )
    commercial_summary = {
        "operating_model": operating_model,
        "operating_message": operating_message,
        "discovery_reach": discovery_reach,
        "candidate_games": candidate_output_game_count,
        "detail_view_rate": percent(detail_views, impressions),
        "favourite_after_detail_rate": percent(favourites, detail_views),
        "favourite_impression_rate": percent(favourites, impressions),
        "dismiss_rate": percent(dismissals, impressions),
        "stability_win_count": stability_win_count,
        "stability_scenarios": stability_scenarios,
        "current_best_method": current_best["method_name"] if current_best else None,
        "cluster_count": clustering_summary["selected_k"] if clustering_summary else 0,
        "top_genre": top_genre,
        "opportunity_genre": opportunity_genre,
    }

    return render(
        request,
        "analytics/admin/model_evaluation.html",
        {
            "recent_ml_runs": recent_ml_runs,
            "feedback_counts": feedback_counts,
            "recorded_feedback": recorded_feedback,
            "test_feedback_counts": test_feedback_counts,
            "test_feedback_total": sum(row["count"] for row in test_feedback_counts),
            "system_profile_count": PlayerProfile.objects.filter(
                data_source__in=system_user_sources()
            ).count(),
            "data_coverage": data_coverage,
            "cohort_popular_games": cohort_popular_games,
            "candidate_output_games": candidate_output_games,
            "candidate_output_players": candidate_output_players,
            "candidate_output_game_count": candidate_output_game_count,
            "genre_position_rows": genre_position_rows,
            "commercial_summary": commercial_summary,
            "engagement_satisfaction": engagement_satisfaction,
            "model_cohort_label": model_cohort_label,
            "model_uses_demo_data": model_uses_demo_data,
            "stability_summary": stability_summary,
            "model_freshness": model_freshness,
            "serving_status": serving_status,
            **ml_context,
        },
    )


