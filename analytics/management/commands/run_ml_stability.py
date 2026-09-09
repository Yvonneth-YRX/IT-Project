"""Evaluate demo recommendation and clustering results across seeds and scales."""

import math
import random
from collections import Counter
from statistics import mean, pstdev

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from analytics.demo_generation import (
    ARCHETYPES,
    history_count_for,
    interaction_time,
    preference_positive_probability,
    steam_positive_fraction,
    weighted_sample,
)
from analytics.ml_experiments import (
    GameFeatures,
    InteractionRecord,
    build_leave_last_positive_cases,
    evaluate_recommendation_method,
    fit_kmeans_profiles,
)
from analytics.models import AnalysisRun, Game


METHODS = (
    "global_popularity",
    "genre_overlap",
    "content_v2",
)


class Command(BaseCommand):
    """Run reproducible in-memory scenarios without replacing dashboard users."""

    help = "Run multi-seed, multi-scale demo stability experiments."

    def add_arguments(self, parser):
        parser.add_argument("--seeds", default="42,73,101,314,20260819")
        parser.add_argument("--player-sizes", default="320,600")
        parser.add_argument("--games", type=int, default=180)
        parser.add_argument("--interactions-per-player", type=int, default=28)
        parser.add_argument("--top-k", type=int, default=10)
        parser.add_argument("--min-history", type=int, default=5)
        parser.add_argument("--cluster-min-k", type=int, default=2)
        parser.add_argument("--cluster-max-k", type=int, default=6)

    def handle(self, *args, **options):
        seeds = self.parse_integer_list(options["seeds"], "seeds")
        player_sizes = self.parse_integer_list(options["player_sizes"], "player-sizes")
        self.validate_options(options, seeds, player_sizes)
        games, game_objects = self.load_games(options["games"])
        genre_pool = sorted({genre for game in game_objects for genre in (game.genres or [])})
        reference_at = timezone.now()
        reference_date = timezone.localdate(reference_at)
        scenarios = []

        for player_count in player_sizes:
            for seed in seeds:
                scenario = self.run_scenario(
                    seed=seed,
                    player_count=player_count,
                    interactions_per_player=options["interactions_per_player"],
                    top_k=options["top_k"],
                    min_history=options["min_history"],
                    min_k=options["cluster_min_k"],
                    max_k=options["cluster_max_k"],
                    games=games,
                    game_objects=game_objects,
                    genre_pool=genre_pool,
                    reference_at=reference_at,
                )
                scenarios.append(scenario)
                self.stdout.write(
                    f"players={player_count}, seed={seed}: "
                    f"Content V2 HR@{options['top_k']}="
                    f"{scenario['methods']['content_v2']['hit_rate']:.4f}, "
                    f"K={scenario['clustering']['selected_k']}"
                )

        metrics = self.aggregate_results(
            scenarios,
            player_sizes,
            seeds,
            options["top_k"],
        )
        data_version = (
            f"demo-stability-{reference_date.isoformat()}-"
            f"s{len(seeds)}-n{'-'.join(str(size) for size in player_sizes)}"
        )
        with transaction.atomic():
            run = AnalysisRun.objects.create(
                task_type="stability_evaluation",
                method_name="multi_seed_scale_validation",
                method_version="v2",
                data_version=data_version,
                feature_names=[
                    "preferred_genres",
                    "time_ordered_reviews",
                    "total_playtime",
                    "positive_rate",
                    "genre_diversity",
                    "days_since_last_active",
                ],
                parameters={
                    "seeds": seeds,
                    "player_sizes": player_sizes,
                    "games": len(games),
                    "interactions_per_player": options["interactions_per_player"],
                    "top_k": options["top_k"],
                    "min_history": options["min_history"],
                    "candidate_k": list(
                        range(options["cluster_min_k"], options["cluster_max_k"] + 1)
                    ),
                    "execution_mode": "in_memory_non_destructive",
                    "generator_contract": "shared_demo_archetypes_v2",
                },
                metrics=metrics,
                sample_size=sum(row["eligible_players"] for row in scenarios),
                reference_date=reference_date,
            )
        self.stdout.write(
            self.style.SUCCESS(
                f"Stability run {run.id} saved: {len(scenarios)} scenarios across "
                f"{len(seeds)} seeds and {len(player_sizes)} player sizes."
            )
        )

    @staticmethod
    def parse_integer_list(raw_value, label):
        """Parse a comma-separated list while rejecting ambiguous values."""
        try:
            values = [int(value.strip()) for value in raw_value.split(",") if value.strip()]
        except ValueError as exc:
            raise CommandError(f"{label} must contain comma-separated integers.") from exc
        values = list(dict.fromkeys(values))
        if not values:
            raise CommandError(f"{label} cannot be empty.")
        return values

    @staticmethod
    def validate_options(options, seeds, player_sizes):
        """Bound the experiment so accidental commands remain practical."""
        if len(seeds) < 2:
            raise CommandError("At least two seeds are required for stability analysis.")
        if len(player_sizes) < 2:
            raise CommandError("At least two player sizes are required for scale analysis.")
        if len(seeds) * len(player_sizes) > 20:
            raise CommandError("A stability run may contain at most 20 scenarios.")
        if any(seed < 0 for seed in seeds):
            raise CommandError("Seeds must be non-negative integers.")
        if any(size < 10 or size > 2000 for size in player_sizes):
            raise CommandError("Player sizes must be between 10 and 2000.")
        if not 10 <= options["games"] <= 400:
            raise CommandError("games must be between 10 and 400.")
        if not 5 <= options["interactions_per_player"] < options["games"]:
            raise CommandError("interactions-per-player must be at least 5 and below games.")
        if options["top_k"] < 1 or options["top_k"] >= options["games"]:
            raise CommandError("top-k must be positive and below games.")
        if options["min_history"] < 2:
            raise CommandError("min-history must be at least 2.")
        if options["cluster_min_k"] < 2 or options["cluster_max_k"] < options["cluster_min_k"]:
            raise CommandError("The cluster K range is invalid.")

    @staticmethod
    def load_games(limit):
        """Load the same reviewed, metadata-rich catalogue used by the demo generator."""
        game_objects = list(
            Game.objects.select_related("steam_review_summary")
            .filter(steam_review_summary__total_reviews__gt=0)
            .exclude(genres=[])
            .order_by("-steam_review_summary__total_reviews", "title")[:limit]
        )
        if len(game_objects) < limit:
            raise CommandError(
                f"Only {len(game_objects)} reviewed games with genre metadata are available; "
                f"{limit} were requested."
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
            for game in game_objects
        }
        return games, game_objects

    def run_scenario(
        self,
        *,
        seed,
        player_count,
        interactions_per_player,
        top_k,
        min_history,
        min_k,
        max_k,
        games,
        game_objects,
        genre_pool,
        reference_at,
    ):
        """Generate one in-memory cohort and evaluate all methods on identical cases."""
        generator = random.Random(seed)
        interactions = []
        cluster_rows = []
        history_sizes = []
        inactivity_values = []
        for player_id in range(1, player_count + 1):
            archetype = ARCHETYPES[(player_id - 1) % len(ARCHETYPES)]
            preferences = [genre for genre in archetype["genres"] if genre in genre_pool]
            if not preferences:
                preferences = generator.sample(genre_pool, k=min(3, len(genre_pool)))
            preference_set = set(preferences)
            weights = [
                1 + 7 * len(preference_set & set(game.genres or []))
                for game in game_objects
            ]
            history_count = history_count_for(
                archetype,
                interactions_per_player,
                generator,
            )
            selected_games = weighted_sample(
                game_objects,
                weights,
                history_count,
                generator,
            )
            target_inactivity_days = generator.randint(*archetype["activity"])
            positive_count = decisive_count = total_playtime = 0
            latest_at = None
            for position, game in enumerate(selected_games):
                positive_probability = preference_positive_probability(
                    archetype,
                    preference_set,
                    game,
                    steam_positive_fraction(game),
                )
                draw = generator.random()
                is_positive = draw < positive_probability
                if is_positive:
                    positive_count += 1
                    decisive_count += 1
                elif draw >= positive_probability + 0.1:
                    decisive_count += 1
                occurred_at = interaction_time(
                    reference_at,
                    len(selected_games),
                    position,
                    target_inactivity_days,
                    generator,
                )
                playtime = generator.randint(*archetype["playtime"])
                total_playtime += playtime
                latest_at = max(latest_at, occurred_at) if latest_at else occurred_at
                interactions.append(
                    InteractionRecord(
                        player_id=player_id,
                        game_id=game.id,
                        occurred_at=occurred_at,
                        is_positive=is_positive,
                    )
                )
            positive_rate = positive_count / decisive_count if decisive_count else 0
            inactive_days = max(0, (reference_at - latest_at).days) if latest_at else 0
            history_sizes.append(len(selected_games))
            inactivity_values.append(inactive_days)
            cluster_rows.append(
                (
                    player_id,
                    math.log1p(total_playtime),
                    math.log1p(len(selected_games)),
                    positive_rate,
                    len(preferences),
                    inactive_days,
                )
            )

        cases = build_leave_last_positive_cases(interactions, min_history=min_history)
        if not cases:
            raise CommandError(
                f"Seed {seed} with {player_count} players produced no eligible cases."
            )
        method_results = {}
        for method in METHODS:
            metrics = evaluate_recommendation_method(
                method,
                cases,
                games,
                interactions,
                [top_k],
            )
            method_results[method] = {
                "hit_rate": metrics[f"hit_rate_at_{top_k}"],
                "ndcg": metrics[f"ndcg_at_{top_k}"],
                "mrr": metrics["mrr"],
                "coverage": metrics["catalogue_coverage_at_max_k"],
            }
        clustering = fit_kmeans_profiles(
            cluster_rows,
            min_k=min_k,
            max_k=max_k,
            random_seed=seed,
        )
        return {
            "seed": seed,
            "players": player_count,
            "eligible_players": len(cases),
            "interaction_count": len(interactions),
            "history_size_range": [min(history_sizes), max(history_sizes)],
            "inactivity_days_range": [min(inactivity_values), max(inactivity_values)],
            "methods": method_results,
            "clustering": {
                "selected_k": clustering["selected_k"],
                "silhouette": clustering["silhouette_score"],
                "stability_ari": clustering["stability_ari_mean"],
                "smallest_cluster_share": clustering["smallest_cluster_share"],
            },
        }

    @staticmethod
    def summarise(values):
        """Return population mean and spread for a complete scenario set."""
        return {
            "mean": mean(values),
            "stddev": pstdev(values),
            "minimum": min(values),
            "maximum": max(values),
        }

    def aggregate_results(self, scenarios, player_sizes, seeds, top_k):
        """Aggregate scenario metrics without averaging across unequal scale groups."""
        by_size = {}
        for player_size in player_sizes:
            rows = [row for row in scenarios if row["players"] == player_size]
            method_summary = {}
            for method in METHODS:
                method_summary[method] = {
                    metric: self.summarise(
                        [row["methods"][method][metric] for row in rows]
                    )
                    for metric in ("hit_rate", "ndcg", "mrr", "coverage")
                }
            differences = [
                row["methods"]["content_v2"]["hit_rate"]
                - row["methods"]["global_popularity"]["hit_rate"]
                for row in rows
            ]
            k_counts = Counter(row["clustering"]["selected_k"] for row in rows)
            by_size[str(player_size)] = {
                "scenario_count": len(rows),
                "eligible_players": self.summarise(
                    [row["eligible_players"] for row in rows]
                ),
                "methods": method_summary,
                "content_v2_difference_vs_global": self.summarise(differences),
                "content_v2_win_count": sum(value > 0 for value in differences),
                "k_distribution": {
                    str(k): k_counts[k] for k in sorted(k_counts)
                },
                "silhouette": self.summarise(
                    [row["clustering"]["silhouette"] for row in rows]
                ),
                "stability_ari": self.summarise(
                    [row["clustering"]["stability_ari"] for row in rows]
                ),
            }
        all_differences = [
            row["methods"]["content_v2"]["hit_rate"]
            - row["methods"]["global_popularity"]["hit_rate"]
            for row in scenarios
        ]
        all_k_counts = Counter(row["clustering"]["selected_k"] for row in scenarios)
        return {
            "top_k": top_k,
            "scenario_count": len(scenarios),
            "seed_count": len(seeds),
            "scale_count": len(player_sizes),
            "by_size": by_size,
            "overall": {
                "content_v2_win_count": sum(value > 0 for value in all_differences),
                "content_v2_difference_vs_global": self.summarise(all_differences),
                "k_distribution": {
                    str(k): all_k_counts[k] for k in sorted(all_k_counts)
                },
            },
            "scenarios": scenarios,
        }
