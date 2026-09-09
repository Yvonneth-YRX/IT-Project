"""Shared definitions for reproducible preference-driven demo behaviour."""

from datetime import timedelta

from .models import PlayerProfile


ARCHETYPES = (
    {
        "label": "Loyal enthusiasts",
        "segment": PlayerProfile.Segment.HARDCORE,
        "genres": ("Strategy", "Simulation", "Management"),
        "activity": (0, 14),
        "playtime": (420, 1600),
        "history_ratio": (0.65, 1.0),
        "sentiment_bias": 0.22,
    },
    {
        "label": "Engaged critics",
        "segment": PlayerProfile.Segment.COMPETITIVE,
        "genres": ("Action", "Adventure", "RPG"),
        "activity": (0, 24),
        "playtime": (420, 1600),
        "history_ratio": (0.65, 0.95),
        "sentiment_bias": -0.24,
    },
    {
        "label": "Satisfied casuals",
        "segment": PlayerProfile.Segment.CASUAL,
        "genres": ("Casual", "Indie", "Puzzle"),
        "activity": (3, 45),
        "playtime": (25, 220),
        "history_ratio": (0.45, 0.75),
        "sentiment_bias": 0.22,
    },
    {
        "label": "Low-engagement critics",
        "segment": PlayerProfile.Segment.CASUAL,
        "genres": ("Sports", "Racing", "Massively Multiplayer", "Action"),
        "activity": (15, 60),
        "playtime": (25, 220),
        "history_ratio": (0.45, 0.75),
        "sentiment_bias": -0.24,
    },
)

POSITIVE_COMMENTS = (
    "The game fits the genres I usually enjoy and kept me engaged.",
    "The core loop, presentation and progression worked well for me.",
    "I would recommend this to players with similar interests.",
    "The mechanics were rewarding and the overall experience felt polished.",
)
NEUTRAL_COMMENTS = (
    "The game has several good ideas, although the experience was uneven.",
    "Some parts worked well while others did not match my preferences.",
)
NEGATIVE_COMMENTS = (
    "The structure did not match the kind of game I normally enjoy.",
    "The pacing and mechanics did not hold my attention.",
    "I would not recommend this based on my experience.",
)


def weighted_sample(items, weights, count, random_generator):
    """Sample without replacement while preserving preference weights."""
    available = list(zip(items, weights))
    selected = []
    for _ in range(min(count, len(available))):
        choice = random_generator.choices(
            range(len(available)),
            weights=[weight for _, weight in available],
            k=1,
        )[0]
        item, _ = available.pop(choice)
        selected.append(item)
    return selected


def history_count_for(archetype, maximum, random_generator, *, minimum=5):
    """Sample a history length from the archetype range used by every demo path."""
    low_ratio, high_ratio = archetype["history_ratio"]
    lower = max(minimum, round(maximum * low_ratio))
    upper = max(lower, round(maximum * high_ratio))
    return random_generator.randint(lower, upper)


def steam_positive_fraction(game, fallback=0.5):
    """Read a cached Steam percentage without replacing a valid zero with fallback."""
    summary = game.live_review_summary
    if summary is None or summary.positive_percentage is None:
        return fallback
    return float(summary.positive_percentage) / 100


def preference_positive_probability(archetype, preferences, game, steam_fraction):
    """Apply the same bounded preference-and-context rule in all demo generators."""
    preference_set = set(preferences)
    overlap = len(preference_set & set(game.genres or []))
    affinity = overlap / max(len(preference_set), 1)
    probability = (
        0.18
        + 0.62 * affinity
        + 0.15 * steam_fraction
        + archetype["sentiment_bias"]
    )
    return min(0.95, max(0.08, probability))


def interaction_time(reference_at, history_size, position, inactivity_days, random_generator):
    """Create ordered histories whose latest event preserves archetype inactivity."""
    days_ago = (
        inactivity_days
        + int((history_size - position - 1) * 360 / max(history_size - 1, 1))
        + random_generator.randint(0, 3)
    )
    return reference_at - timedelta(
        days=days_ago,
        hours=random_generator.randint(0, 23),
        minutes=random_generator.randint(0, 59),
    )
