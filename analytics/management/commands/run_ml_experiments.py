"""Run recommendation and clustering experiments on system-user data."""

import math
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Count

from analytics.ml_experiments import (
    GameFeatures,
    InteractionRecord,
    build_leave_last_positive_cases,
    evaluate_recommendation_method,
    fit_kmeans_profiles,
    paired_bootstrap_difference,
    rank_recommendations,
    segment_metrics,
    temporal_window_metrics,
)
from analytics.data_mode import OBSERVED_USER_SOURCES, include_generated_data
from analytics.models import (
    AnalysisRun,
    Game,
    PlayerGameInteraction,
    PlayerProfile,
    RecommendationDelivery,
    RecommendationEvent,
)
from analytics.views import dataset_reference_at


RECOMMENDATION_METHODS = (
    "global_popularity",
    "genre_overlap",
    "content_v2",
)
CLUSTER_FEATURES = (
    "log_total_playtime",
    "log_review_count",
    "positive_rate",
    "genre_diversity",
    "days_since_last_active",
)


class Command(BaseCommand):
    """Evaluate recommendation baselines and fit a K-Means player model."""

    help = "Run leakage-aware recommendation evaluation and K-Means clustering."

    def add_arguments(self, parser):
        """Define experiment controls that affect repeatability and sample size."""
        parser.add_argument("--top-k", nargs="+", type=int, default=[5, 10])
        parser.add_argument("--min-history", type=int, default=2)
        parser.add_argument("--cluster-min-k", type=int, default=2)
        parser.add_argument("--cluster-max-k", type=int, default=8)
        parser.add_argument("--random-seed", type=int, default=42)
        parser.add_argument("--skip-recommendation", action="store_true")
        parser.add_argument("--skip-clustering", action="store_true")
        parser.add_argument("--bootstrap-resamples", type=int, default=1000)
        parser.add_argument("--generate-shadow", action="store_true")
        parser.add_argument("--shadow-player-limit", type=int, default=100)
        parser.add_argument("--data-mode", choices=["observed", "demo"])

    def handle(self, *args, **options):
        """Run selected experiments and persist their metrics and parameters."""
        self.data_mode = options["data_mode"] or (
            "demo" if include_generated_data() else "observed"
        )
        top_ks = sorted(set(options["top_k"]))
        if not top_ks or any(k <= 0 for k in top_ks):
            raise CommandError("--top-k values must be positive integers.")
        if options["min_history"] < 1:
            raise CommandError("--min-history must be at least 1.")
        if options["cluster_min_k"] < 2:
            raise CommandError("--cluster-min-k must be at least 2.")
        if options["cluster_max_k"] < options["cluster_min_k"]:
            raise CommandError("--cluster-max-k must not be smaller than --cluster-min-k.")
        if options["skip_recommendation"] and options["skip_clustering"]:
            raise CommandError("At least one experiment must be enabled.")

        # Model time follows the selected cohort rather than the server clock.
        reference_at = (
            self.review_interactions()
            .order_by("-occurred_at")
            .values_list("occurred_at", flat=True)
            .first()
            or dataset_reference_at()
        )
        data_version = self.data_version(reference_at.date())
        completed = 0

        if not options["skip_recommendation"]:
            completed += self.run_recommendation_experiments(
                top_ks=top_ks,
                min_history=options["min_history"],
                reference_date=reference_at.date(),
                data_version=data_version,
                bootstrap_resamples=options["bootstrap_resamples"],
                random_seed=options["random_seed"],
                generate_shadow=options["generate_shadow"],
                shadow_player_limit=options["shadow_player_limit"],
            )
            completed += self.run_feedback_readiness(
                reference_date=reference_at.date(),
                data_version=data_version,
            )

        if not options["skip_clustering"]:
            completed += self.run_clustering_experiment(
                min_k=options["cluster_min_k"],
                max_k=options["cluster_max_k"],
                random_seed=options["random_seed"],
                reference_at=reference_at,
                data_version=data_version,
            )

        if not completed:
            raise CommandError("No experiment could be completed with the available data.")
        self.stdout.write(self.style.SUCCESS(f"Completed {completed} machine-learning experiment runs."))

    def review_interactions(self):
        """Return the review events selected for the requested experiment mode."""
        sources = (
            (PlayerProfile.DataSource.SYNTHETIC_LOCAL,)
            if self.data_mode == "demo"
            else OBSERVED_USER_SOURCES
        )
        queryset = PlayerGameInteraction.objects.filter(
            player__data_source__in=sources,
            event_type=PlayerGameInteraction.EventType.REVIEW,
        )
        if self.data_mode == "demo":
            return queryset.filter(external_review_id__startswith="demo-")
        return queryset.exclude(external_review_id__startswith="demo-")

    def data_version(self, reference_date):
        """Identify the selected system-user cohort and its retained interactions."""
        if self.data_mode == "demo":
            return (
                f"demo-{reference_date.isoformat()}-"
                f"p{PlayerProfile.objects.filter(data_source=PlayerProfile.DataSource.SYNTHETIC_LOCAL).count()}-"
                f"g{self.review_interactions().values('game_id').distinct().count()}-"
                f"i{self.review_interactions().count()}"
            )
        return (
            f"observed-{reference_date.isoformat()}-"
            f"p{PlayerProfile.objects.filter(data_source__in=OBSERVED_USER_SOURCES).count()}-"
            f"g{self.review_interactions().values('game_id').distinct().count()}-"
            f"i{self.review_interactions().count()}"
        )

    def load_recommendation_data(self):
        """Load compact immutable records for the offline ranking evaluation."""
        interaction_queryset = self.review_interactions().order_by("occurred_at", "id")
        game_queryset = Game.objects.all()
        if self.data_mode == "demo":
            game_queryset = game_queryset.filter(
                id__in=interaction_queryset.values("game_id").distinct()
            )
        games = {
            game.id: GameFeatures(
                game_id=game.id,
                genres=frozenset(game.genres or []),
                rating=float(game.average_rating or 0),
                recommendations_total=game.recommendations_total or 0,
                categories=frozenset(game.categories or []),
                price=float(game.price or 0),
                platforms=frozenset(
                    name
                    for name, supported in (
                        ("windows", game.supports_windows),
                        ("mac", game.supports_mac),
                        ("linux", game.supports_linux),
                    )
                    if supported
                ),
                release_date=game.release_date,
            )
            for game in game_queryset.only(
                "id",
                "genres",
                "average_rating",
                "recommendations_total",
                "categories",
                "price",
                "supports_windows",
                "supports_mac",
                "supports_linux",
                "release_date",
            )
        }
        interactions = [
            InteractionRecord(
                player_id=row.player_id,
                game_id=row.game_id,
                occurred_at=row.occurred_at,
                is_positive=row.is_recommended is True,
            )
            for row in interaction_queryset.only(
                "player_id",
                "game_id",
                "occurred_at",
                "is_recommended",
            )
            .filter(game_id__in=games)
        ]
        return games, interactions

    def run_recommendation_experiments(
        self,
        *,
        top_ks,
        min_history,
        reference_date,
        data_version,
        bootstrap_resamples,
        random_seed,
        generate_shadow,
        shadow_player_limit,
    ):
        """Compare three ranking methods on the same withheld targets."""
        games, interactions = self.load_recommendation_data()
        cases = build_leave_last_positive_cases(interactions, min_history=min_history)
        if not games or not cases:
            self.stderr.write("Recommendation evaluation skipped: insufficient eligible data.")
            return 0

        completed = 0
        results = {}
        segment_by_player = dict(PlayerProfile.objects.values_list("id", "segment"))
        for method in RECOMMENDATION_METHODS:
            metrics, outcomes = evaluate_recommendation_method(
                method,
                cases,
                games,
                interactions,
                top_ks,
                return_outcomes=True,
            )
            metrics["temporal_windows"] = temporal_window_metrics(outcomes, max(top_ks))
            metrics["segment_metrics"] = segment_metrics(outcomes, segment_by_player, max(top_ks))
            parameters = {
                "data_mode": self.data_mode,
                "split": "leave_last_unseen_positive_out",
                "min_history": min_history,
                "top_k": top_ks,
                "candidate_policy": (
                    "released_unseen_games_with_content_and_platform_compatibility"
                    if method == "content_v2"
                    else "all_released_catalogue_games_not_seen_before_target"
                ),
                "temporal_feature_policy": (
                    "stable_content_only; current price, rating and popularity excluded"
                    if method == "content_v2"
                    else "current catalogue fields used where required by the baseline"
                ),
            }
            feature_names = [
                "positive_genre_overlap",
                "average_rating",
                "recommendations_total",
            ]
            if method == "content_v2":
                feature_names = [
                    "genre_tfidf",
                    "category_tfidf",
                    "platform_compatibility",
                    "release_date_eligibility",
                    "interaction_recency",
                ]
            run = self.persist_run(
                task_type="recommendation_evaluation",
                method_name=method,
                method_version=(
                    "v2-demo"
                    if method == "content_v2" and self.data_mode == "demo"
                    else "v2"
                    if method == "content_v2"
                    else "v1-demo"
                    if self.data_mode == "demo"
                    else "v1"
                ),
                data_version=data_version,
                feature_names=feature_names,
                parameters=parameters,
                metrics=metrics,
                sample_size=len(cases),
                reference_date=reference_date,
            )
            results[method] = {"metrics": metrics, "outcomes": outcomes, "run": run}
            completed += 1
            self.stdout.write(
                f"{method}: HR@{max(top_ks)}={metrics[f'hit_rate_at_{max(top_ks)}']:.4f}, "
                f"NDCG@{max(top_ks)}={metrics[f'ndcg_at_{max(top_ks)}']:.4f}"
            )

        baseline = results.get("global_popularity")
        candidate = results.get("content_v2")
        if baseline and candidate:
            max_k = max(top_ks)
            comparison = paired_bootstrap_difference(
                baseline["outcomes"],
                candidate["outcomes"],
                max_k,
                resamples=bootstrap_resamples,
                random_seed=random_seed,
            )
            candidate_metrics = candidate["metrics"]
            candidate_metrics[f"hit_rate_difference_vs_global_at_{max_k}"] = comparison["difference"]
            candidate_metrics[f"hit_rate_difference_ci_low_at_{max_k}"] = comparison["ci_low"]
            candidate_metrics[f"hit_rate_difference_ci_high_at_{max_k}"] = comparison["ci_high"]
            candidate_run = candidate["run"]
            candidate_run.metrics = candidate_metrics
            candidate_run.save(update_fields=["metrics"])
            self.persist_recommendation_conclusion(
                candidate_run,
                baseline["metrics"],
                candidate_metrics,
                comparison,
                max_k,
            )
            if generate_shadow:
                self.generate_shadow_rankings(
                    candidate_run,
                    cases,
                    games,
                    interactions,
                    limit=shadow_player_limit,
                    top_k=max_k,
                )
        return completed

    def persist_recommendation_conclusion(
        self,
        candidate_run,
        baseline_metrics,
        candidate_metrics,
        comparison,
        max_k,
    ):
        """Save an answer-first recommendation conclusion and deployment gates."""
        candidate_better = comparison["difference"] > 0
        statistically_supported = comparison["ci_low"] > 0
        baseline_hit_rate = baseline_metrics[f"hit_rate_at_{max_k}"]
        candidate_hit_rate = candidate_metrics[f"hit_rate_at_{max_k}"]
        coverage_retained = candidate_metrics["catalogue_coverage_at_max_k"] >= (
            baseline_metrics["catalogue_coverage_at_max_k"] * 0.5
        )
        baseline_windows = baseline_metrics.get("temporal_windows", [])
        candidate_windows = candidate_metrics.get("temporal_windows", [])
        temporal_guardrail = bool(candidate_windows) and all(
            candidate["hit_rate"] >= baseline["hit_rate"]
            for baseline, candidate in zip(baseline_windows, candidate_windows)
        )
        baseline_segments = baseline_metrics.get("segment_metrics", {})
        candidate_segments = candidate_metrics.get("segment_metrics", {})
        segment_guardrail = all(
            candidate_segments[name]["hit_rate"] >= values["hit_rate"]
            for name, values in baseline_segments.items()
            if name in candidate_segments and candidate_segments[name]["sample_size"] >= 30
        )
        status = (
            "shadow_ready"
            if (
                candidate_better
                and statistically_supported
                and coverage_retained
                and temporal_guardrail
                and segment_guardrail
            )
            else "not_ready"
        )
        decision = (
            "Run Content V2 in shadow mode; offline evidence supports an improvement, but online feedback is still required."
            if status == "shadow_ready"
            else "Keep global popularity as the benchmark and continue offline development; Content V2 has not passed the shadow gate."
        )
        candidate_run.metrics = {
            **(candidate_run.metrics or {}),
            "decision_summary": {
                "research_question": "Does recency-weighted TF-IDF content ranking outperform global popularity for the next positive game?",
                "status": status,
                "decision": decision,
                "primary_finding": (
                    f"Content V2 Hit Rate@{max_k} is {candidate_hit_rate:.2%} versus "
                    f"{baseline_hit_rate:.2%} for global popularity; the paired difference "
                    f"is {comparison['difference']:.2%}."
                ),
                "evidence": {
                    "metric_k": max_k,
                    "sample_size": candidate_run.sample_size,
                    "baseline_hit_rate": baseline_hit_rate,
                    "candidate_hit_rate": candidate_hit_rate,
                    "difference": comparison["difference"],
                    "confidence_interval": [comparison["ci_low"], comparison["ci_high"]],
                    "temporal_windows": candidate_metrics["temporal_windows"],
                    "segment_metrics": candidate_metrics["segment_metrics"],
                },
                "possible_explanations": [
                    "TF-IDF may separate informative genres and categories from common labels.",
                    "Candidate restrictions may better match the catalogue shown to a player.",
                    "Review history may still be too sparse to represent current intent.",
                ],
                "limitations": [
                    "Offline review replay does not measure recommendation impressions, clicks, purchases or satisfaction.",
                    "Each player contributes one withheld positive target.",
                    "Demo-mode results reflect the generator design; observed mode may remain sparse until more users participate.",
                ],
                "recommended_actions": [
                    "Inspect temporal and player-segment regressions before promotion.",
                    "Collect recommendation impressions and explicit feedback.",
                    "Use shadow mode before any user-visible replacement.",
                ],
                "deployment_gates": [
                    {"name": "beats_global_popularity", "label": "Beats global popularity", "passed": candidate_better},
                    {"name": "paired_ci_above_zero", "label": "Paired CI above zero", "passed": statistically_supported},
                    {"name": "coverage_guardrail", "label": "Catalogue coverage", "passed": coverage_retained},
                    {"name": "temporal_guardrail", "label": "Time-window consistency", "passed": temporal_guardrail},
                    {"name": "segment_guardrail", "label": "Player-segment consistency", "passed": segment_guardrail},
                    {"name": "online_validation", "label": "Online validation", "passed": False},
                ],
            },
        }
        candidate_run.save(update_fields=["metrics"])

    def generate_shadow_rankings(self, run, cases, games, interactions, *, limit, top_k):
        """Persist non-visible Content V2 rankings for operational comparison."""
        # Keep shadow outputs attached to earlier AnalysisRun records. Removing
        # every row with the same display version would make those runs impossible
        # to audit even though their aggregate metrics remain in the database.
        RecommendationDelivery.objects.filter(analysis_run=run).delete()
        deliveries = []
        for case in cases[:limit]:
            ranking = rank_recommendations("content_v2", case, games, interactions)[:top_k]
            for rank_position, game_id in enumerate(ranking, start=1):
                deliveries.append(
                    RecommendationDelivery(
                        player_id=case.player_id,
                        game_id=game_id,
                        analysis_run=run,
                        model_name="content_v2",
                        model_version=run.method_version,
                        rank_position=rank_position,
                        score=1 / rank_position,
                        reason="Shadow-only Content V2 rank generated from earlier positive preferences.",
                        is_shadow=True,
                    )
                )
        RecommendationDelivery.objects.bulk_create(deliveries, batch_size=1000)
        self.stdout.write(f"content_v2 shadow deliveries: {len(deliveries)}")

    def run_feedback_readiness(self, *, reference_date, data_version):
        """Record whether first-party feedback is dense enough for collaborative training."""
        if self.data_mode == "demo":
            observed_events = RecommendationEvent.objects.filter(
                player__data_source=PlayerProfile.DataSource.SYNTHETIC_LOCAL,
                model_name="demo_hybrid_v1",
            )
        else:
            observed_events = RecommendationEvent.objects.filter(
                player__data_source__in=[
                    PlayerProfile.DataSource.LOCAL,
                    PlayerProfile.DataSource.STEAM_CONNECTED,
                ]
            ).exclude(model_name__in=["demo_hybrid_v1", "synthetic_local_demo"])
        impressions = observed_events.filter(event_type="impression").values(
            "delivery_id"
        ).distinct().count()
        positive_events = observed_events.filter(
            event_type__in=["click", "detail_view", "favourite"]
        )
        # A click, detail view and favourite from the same delivery are one
        # positive recommendation example for training-readiness purposes.
        positive_count = positive_events.values("delivery_id").distinct().count()
        eligible_players = (
            positive_events.values("player_id")
            .annotate(total=Count("delivery_id", distinct=True))
            .filter(total__gte=3)
            .count()
        )
        covered_games = positive_events.values("game_id").distinct().count()
        thresholds = (
            {"impressions": 5000, "positive_events": 1000, "eligible_players": 200, "covered_games": 100}
            if self.data_mode == "demo"
            else {"impressions": 5000, "positive_events": 1000, "eligible_players": 200, "covered_games": 200}
        )
        gates = {
            "impressions_threshold": impressions >= thresholds["impressions"],
            "positive_events_threshold": positive_count >= thresholds["positive_events"],
            "eligible_players_threshold": eligible_players >= thresholds["eligible_players"],
            "covered_games_threshold": covered_games >= thresholds["covered_games"],
        }
        run = self.persist_run(
            task_type="feedback_readiness",
            method_name="implicit_feedback_gate",
            method_version="v1",
            data_version=data_version,
            feature_names=["impression", "click", "detail_view", "favourite", "dismiss"],
            parameters={
                "data_mode": self.data_mode,
                "thresholds": thresholds,
                "counting_unit": "distinct recommendation deliveries",
            },
            metrics={
                "impressions": impressions,
                "positive_events": positive_count,
                "eligible_players": eligible_players,
                "covered_games": covered_games,
                "all_gates_passed": all(gates.values()),
            },
            sample_size=impressions,
            reference_date=reference_date,
        )
        run.metrics = {
            **run.metrics,
            "decision_summary": {
                "status": "ready" if all(gates.values()) else "not_ready",
                "decision": (
                "Collaborative training may begin with a held-out temporal evaluation."
                if all(gates.values())
                else "Continue collecting exposure and feedback data; do not train collaborative filtering yet."
                ),
                "deployment_gates": [
                    {"name": name, "passed": passed} for name, passed in gates.items()
                ],
            },
        }
        run.save(update_fields=["metrics"])
        return 1

    def player_feature_rows(self, reference_at):
        """Build clustering inputs from the same retained reviews used by evaluation."""
        sources = (
            (PlayerProfile.DataSource.SYNTHETIC_LOCAL,)
            if self.data_mode == "demo"
            else OBSERVED_USER_SOURCES
        )
        features = {}
        interactions = PlayerGameInteraction.objects.select_related("game").filter(
            player__data_source__in=sources,
            event_type=PlayerGameInteraction.EventType.REVIEW,
            occurred_at__lte=reference_at,
        )
        for interaction in interactions:
            row = features.setdefault(
                interaction.player_id,
                {
                    "playtime": 0,
                    "reviews": 0,
                    "positives": 0,
                    "decisive": 0,
                    "genres": set(),
                    "last_active": None,
                },
            )
            row["playtime"] += interaction.playtime_minutes or 0
            row["reviews"] += 1
            if interaction.is_recommended is not None:
                row["decisive"] += 1
                row["positives"] += int(interaction.is_recommended)
            row["genres"].update(interaction.game.genres or [])
            if row["last_active"] is None or interaction.occurred_at > row["last_active"]:
                row["last_active"] = interaction.occurred_at

        rows = []
        for player_id, feature in features.items():
            days_since_active = max(
                0,
                (reference_at.date() - feature["last_active"].date()).days,
            )
            positive_rate = (
                feature["positives"] / feature["decisive"]
                if feature["decisive"]
                else 0
            )
            # Log transforms reduce the influence of long-tailed activity counts.
            rows.append(
                (
                    player_id,
                    math.log1p(feature["playtime"]),
                    math.log1p(feature["reviews"]),
                    positive_rate,
                    float(len(feature["genres"])),
                    float(days_since_active),
                )
            )
        return rows

    def run_clustering_experiment(
        self,
        *,
        min_k,
        max_k,
        random_seed,
        reference_at,
        data_version,
    ):
        """Fit candidate K-Means models and persist the best silhouette result."""
        feature_rows = self.player_feature_rows(reference_at)
        try:
            result = fit_kmeans_profiles(
                feature_rows,
                min_k=min_k,
                max_k=max_k,
                random_seed=random_seed,
            )
        except ValueError as exc:
            self.stderr.write(f"K-Means skipped: {exc}")
            return 0

        metrics = {
            "selected_k": result["selected_k"],
            "silhouette_score": result["silhouette_score"],
            "inertia": result["inertia"],
            "stability_ari_mean": result["stability_ari_mean"],
            "smallest_cluster_share": result["smallest_cluster_share"],
        }
        parameters = {
            "data_mode": self.data_mode,
            "candidate_k": list(range(min_k, max_k + 1)),
            "random_seed": random_seed,
            "n_init": 20,
            "scaler": "StandardScaler",
            "candidate_scores": result["candidate_scores"],
            "cluster_sizes": result["cluster_sizes"],
            "cluster_centres": result["cluster_centres"],
            "stability_ari_scores": result["stability_ari_scores"],
            "smallest_cluster_size": result["smallest_cluster_size"],
            "assignment_count": len(result["assignments"]),
            "interpretation_note": "Cluster numbers are descriptive and are not player personas.",
        }
        self.persist_run(
            task_type="player_clustering",
            method_name="kmeans",
            method_version="v1",
            data_version=data_version,
            feature_names=list(CLUSTER_FEATURES),
            parameters=parameters,
            metrics=metrics,
            sample_size=len(feature_rows),
            reference_date=reference_at.date(),
        )
        self.stdout.write(
            f"kmeans: K={result['selected_k']}, silhouette={result['silhouette_score']:.4f}"
        )
        return 1

    def persist_run(
        self,
        *,
        task_type,
        method_name,
        method_version,
        data_version,
        feature_names,
        parameters,
        metrics,
        sample_size,
        reference_date,
    ):
        """Append one versioned run containing all metrics for the method."""
        with transaction.atomic():
            run = AnalysisRun.objects.create(
                task_type=task_type,
                method_name=method_name,
                method_version=method_version,
                data_version=data_version,
                feature_names=feature_names,
                parameters=parameters,
                metrics=metrics,
                sample_size=sample_size,
                reference_date=reference_date,
            )
        return run
