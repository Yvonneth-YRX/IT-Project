"""Reproducible offline experiments for recommendation and player clustering."""

from __future__ import annotations

import math
import random
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime

import numpy as np
from sklearn.cluster import KMeans
from sklearn.metrics import adjusted_rand_score, silhouette_score
from sklearn.preprocessing import StandardScaler


@dataclass(frozen=True)
class GameFeatures:
    """Contain the catalogue fields used by the recommendation baselines."""

    game_id: int
    genres: frozenset[str]
    rating: float
    recommendations_total: int
    categories: frozenset[str] = frozenset()
    price: float = 0.0
    platforms: frozenset[str] = frozenset()
    release_date: date | None = None


@dataclass(frozen=True)
class InteractionRecord:
    """Represent one time-ordered player interaction used by offline evaluation."""

    player_id: int
    game_id: int
    occurred_at: datetime
    is_positive: bool


@dataclass(frozen=True)
class RecommendationCase:
    """Hold one player's training history and withheld positive target."""

    player_id: int
    target_game_id: int
    target_at: datetime
    training: tuple[InteractionRecord, ...]


def build_leave_last_positive_cases(interactions, min_history=2):
    """Build time-ordered evaluation cases with one unseen positive target each."""
    by_player = {}
    for interaction in interactions:
        by_player.setdefault(interaction.player_id, []).append(interaction)

    cases = []
    for player_id, player_rows in by_player.items():
        ordered = sorted(player_rows, key=lambda row: (row.occurred_at, row.game_id))
        # Work backwards so the most recent eligible positive event becomes the target.
        for target_index in range(len(ordered) - 1, -1, -1):
            target = ordered[target_index]
            training = tuple(ordered[:target_index])
            seen_games = {row.game_id for row in training}
            if (
                target.is_positive
                and len(training) >= min_history
                and target.game_id not in seen_games
            ):
                cases.append(
                    RecommendationCase(
                        player_id=player_id,
                        target_game_id=target.game_id,
                        target_at=target.occurred_at,
                        training=training,
                    )
                )
                break
    return cases


def _training_genres(case, games):
    """Return genres from positive training interactions only."""
    genres = set()
    for row in case.training:
        if row.is_positive and row.game_id in games:
            genres.update(games[row.game_id].genres)
    return genres


def _popularity_before(interactions, target_at):
    """Count positive interactions available before an evaluation target."""
    return Counter(
        row.game_id
        for row in interactions
        if row.is_positive and row.occurred_at < target_at
    )


def build_content_statistics(games):
    """Calculate catalogue IDF weights once for the Content V2 ranker."""
    game_count = max(len(games), 1)
    genre_frequency = Counter()
    category_frequency = Counter()
    for game in games.values():
        genre_frequency.update(game.genres)
        category_frequency.update(game.categories)
    return {
        "genre_idf": {
            term: math.log((1 + game_count) / (1 + frequency)) + 1
            for term, frequency in genre_frequency.items()
        },
        "category_idf": {
            term: math.log((1 + game_count) / (1 + frequency)) + 1
            for term, frequency in category_frequency.items()
        },
    }


def _cosine_from_weight_maps(left, right):
    """Return cosine similarity for sparse dictionaries without dense vectors."""
    if not left or not right:
        return 0.0
    shared = set(left) & set(right)
    numerator = sum(left[key] * right[key] for key in shared)
    left_norm = math.sqrt(sum(value * value for value in left.values()))
    right_norm = math.sqrt(sum(value * value for value in right.values()))
    if not left_norm or not right_norm:
        return 0.0
    return numerator / (left_norm * right_norm)


def _content_v2_profile(case, games, statistics, half_life_days=365):
    """Build recency-weighted genre, category, and platform preferences."""
    genre_weights = Counter()
    category_weights = Counter()
    platforms = set()
    for row in case.training:
        game = games.get(row.game_id)
        if not row.is_positive or not game:
            continue
        age_days = max(0, (case.target_at - row.occurred_at).days)
        decay = math.exp(-math.log(2) * age_days / max(half_life_days, 1))
        for genre in game.genres:
            genre_weights[genre] += decay * statistics["genre_idf"].get(genre, 1.0)
        for category in game.categories:
            category_weights[category] += decay * statistics["category_idf"].get(category, 1.0)
        platforms.update(game.platforms)
    return genre_weights, category_weights, platforms


def rank_recommendations(method, case, games, interactions, scoring_context=None):
    """Rank unseen catalogue games for one recommendation evaluation case."""
    seen_games = {row.game_id for row in case.training}
    candidate_ids = [game_id for game_id in games if game_id not in seen_games]
    popularity = _popularity_before(interactions, case.target_at)
    preferred_genres = _training_genres(case, games)
    statistics = scoring_context or build_content_statistics(games)
    v2_profile = None
    if method == "content_v2":
        v2_profile = _content_v2_profile(case, games, statistics)
    scored = []

    for game_id in candidate_ids:
        game = games[game_id]
        genre_overlap = len(preferred_genres & set(game.genres))
        if game.release_date and game.release_date > case.target_at.date():
            continue
        if method == "global_popularity":
            score = float(popularity[game_id])
        elif method == "genre_overlap":
            score = float(genre_overlap)
        elif method == "content_v2":
            genre_weights, category_weights, preferred_platforms = v2_profile
            candidate_genres = {
                genre: statistics["genre_idf"].get(genre, 1.0)
                for genre in game.genres
            }
            candidate_categories = {
                category: statistics["category_idf"].get(category, 1.0)
                for category in game.categories
            }
            genre_similarity = _cosine_from_weight_maps(genre_weights, candidate_genres)
            category_similarity = _cosine_from_weight_maps(category_weights, candidate_categories)
            # A content candidate must share an interpretable preference signal.
            if genre_similarity <= 0 and category_similarity <= 0:
                continue
            if preferred_platforms and game.platforms and not (preferred_platforms & set(game.platforms)):
                continue
            # Price, rating, and recommendation totals are current catalogue values,
            # so V2 excludes them from time-aware replay to avoid future leakage.
            platform_score = 1.0 if preferred_platforms & set(game.platforms) else 0.0
            score = 70.0 * genre_similarity + 25.0 * category_similarity + 5.0 * platform_score
        else:
            raise ValueError(f"Unsupported recommendation method: {method}")

        # Stable tie-breakers make repeated runs produce the same ranking.
        scored.append((score, popularity[game_id], game.rating, -game_id, game_id))

    scored.sort(reverse=True)
    return [row[-1] for row in scored]


def evaluate_recommendation_method(
    method,
    cases,
    games,
    interactions,
    top_ks,
    *,
    return_outcomes=False,
):
    """Evaluate one ranking method against single withheld positive targets."""
    if not cases:
        raise ValueError("No eligible recommendation evaluation cases were found.")

    top_ks = sorted(set(top_ks))
    max_k = max(top_ks)
    hits = {k: 0 for k in top_ks}
    reciprocal_rank_total = 0.0
    ndcg_total = {k: 0.0 for k in top_ks}
    recommended_games = set()
    outcomes = []
    scoring_context = build_content_statistics(games)

    for case in cases:
        ranking = rank_recommendations(
            method,
            case,
            games,
            interactions,
            scoring_context=scoring_context,
        )
        top_ranking = ranking[:max_k]
        recommended_games.update(top_ranking)
        try:
            rank = ranking.index(case.target_game_id) + 1
        except ValueError:
            rank = None

        if rank:
            reciprocal_rank_total += 1.0 / rank
            for k in top_ks:
                if rank <= k:
                    hits[k] += 1
                    ndcg_total[k] += 1.0 / math.log2(rank + 1)
        outcomes.append(
            {
                "player_id": case.player_id,
                "target_at": case.target_at,
                "rank": rank,
                "hits": {str(k): int(bool(rank and rank <= k)) for k in top_ks},
                "ndcg": {
                    str(k): 1.0 / math.log2(rank + 1) if rank and rank <= k else 0.0
                    for k in top_ks
                },
            }
        )

    case_count = len(cases)
    metrics = {
        "eligible_players": case_count,
        "catalogue_size": len(games),
        "mrr": reciprocal_rank_total / case_count,
        "catalogue_coverage_at_max_k": len(recommended_games) / max(len(games), 1),
    }
    for k in top_ks:
        # With one target per player, recall and hit rate are equivalent.
        metrics[f"hit_rate_at_{k}"] = hits[k] / case_count
        metrics[f"recall_at_{k}"] = hits[k] / case_count
        metrics[f"precision_at_{k}"] = hits[k] / (case_count * k)
        metrics[f"ndcg_at_{k}"] = ndcg_total[k] / case_count
    if return_outcomes:
        return metrics, outcomes
    return metrics


def paired_bootstrap_difference(
    baseline_outcomes,
    candidate_outcomes,
    k,
    *,
    resamples=1000,
    random_seed=42,
):
    """Estimate a paired Hit Rate difference and percentile confidence interval."""
    baseline_by_player = {row["player_id"]: row for row in baseline_outcomes}
    candidate_by_player = {row["player_id"]: row for row in candidate_outcomes}
    player_ids = sorted(set(baseline_by_player) & set(candidate_by_player))
    if not player_ids:
        raise ValueError("Paired bootstrap requires shared recommendation cases.")
    differences = [
        candidate_by_player[player_id]["hits"][str(k)]
        - baseline_by_player[player_id]["hits"][str(k)]
        for player_id in player_ids
    ]
    observed = sum(differences) / len(differences)
    generator = random.Random(random_seed)
    samples = []
    for _ in range(resamples):
        samples.append(
            sum(generator.choice(differences) for _ in differences) / len(differences)
        )
    samples.sort()
    lower_index = max(0, int(0.025 * resamples) - 1)
    upper_index = min(resamples - 1, int(0.975 * resamples))
    return {
        "difference": observed,
        "ci_low": samples[lower_index],
        "ci_high": samples[upper_index],
        "resamples": resamples,
    }


def temporal_window_metrics(outcomes, k, window_count=3):
    """Summarise Hit Rate in ordered target-date windows."""
    ordered = sorted(outcomes, key=lambda row: (row["target_at"], row["player_id"]))
    windows = []
    for index in range(window_count):
        start = index * len(ordered) // window_count
        end = (index + 1) * len(ordered) // window_count
        rows = ordered[start:end]
        if not rows:
            continue
        windows.append(
            {
                "window": index + 1,
                "start": rows[0]["target_at"].date().isoformat(),
                "end": rows[-1]["target_at"].date().isoformat(),
                "sample_size": len(rows),
                "hit_rate": sum(row["hits"][str(k)] for row in rows) / len(rows),
                "ndcg": sum(row["ndcg"][str(k)] for row in rows) / len(rows),
            }
        )
    return windows


def segment_metrics(outcomes, segment_by_player, k):
    """Report per-segment sample and Hit Rate to expose uneven performance."""
    grouped = {}
    for row in outcomes:
        segment = segment_by_player.get(row["player_id"], "unknown")
        grouped.setdefault(segment, []).append(row)
    return {
        segment: {
            "sample_size": len(rows),
            "hit_rate": sum(row["hits"][str(k)] for row in rows) / len(rows),
            "ndcg": sum(row["ndcg"][str(k)] for row in rows) / len(rows),
        }
        for segment, rows in sorted(grouped.items())
    }


def fit_kmeans_profiles(feature_rows, min_k=2, max_k=8, random_seed=42):
    """Select K by silhouette score and return cluster diagnostics."""
    if len(feature_rows) < 3:
        raise ValueError("At least three player profiles are required for clustering.")

    player_ids = [row[0] for row in feature_rows]
    raw_features = np.asarray([row[1:] for row in feature_rows], dtype=float)
    scaler = StandardScaler()
    scaled_features = scaler.fit_transform(raw_features)
    highest_k = min(max_k, len(feature_rows) - 1)
    candidate_ks = [k for k in range(min_k, highest_k + 1) if k >= 2]
    if not candidate_ks:
        raise ValueError("The requested K range is not valid for this sample.")

    candidates = []
    for k in candidate_ks:
        model = KMeans(n_clusters=k, random_state=random_seed, n_init=20)
        labels = model.fit_predict(scaled_features)
        # Silhouette is undefined when a fitted model collapses into one cluster.
        score = silhouette_score(scaled_features, labels) if len(set(labels)) > 1 else -1.0
        candidates.append((score, k, model, labels))

    best_score, best_k, best_model, best_labels = max(
        candidates,
        key=lambda item: (item[0], -item[1]),
    )
    stability_scores = []
    for seed_offset in range(1, 5):
        comparison_model = KMeans(
            n_clusters=best_k,
            random_state=random_seed + seed_offset,
            n_init=20,
        )
        comparison_labels = comparison_model.fit_predict(scaled_features)
        # ARI compares partitions without depending on arbitrary cluster numbers.
        stability_scores.append(adjusted_rand_score(best_labels, comparison_labels))

    centres = scaler.inverse_transform(best_model.cluster_centers_)
    cluster_sizes = Counter(int(label) for label in best_labels)
    smallest_cluster_size = min(cluster_sizes.values())
    assignments = {
        player_id: int(label)
        for player_id, label in zip(player_ids, best_labels, strict=True)
    }
    return {
        "selected_k": best_k,
        "silhouette_score": best_score,
        "inertia": float(best_model.inertia_),
        "candidate_scores": {str(k): score for score, k, _, _ in candidates},
        "cluster_sizes": {str(k): cluster_sizes[k] for k in sorted(cluster_sizes)},
        "cluster_centres": centres.tolist(),
        "stability_ari_mean": sum(stability_scores) / len(stability_scores),
        "stability_ari_scores": stability_scores,
        "smallest_cluster_size": smallest_cluster_size,
        "smallest_cluster_share": smallest_cluster_size / len(feature_rows),
        "assignments": assignments,
    }
