"""Fetch and persist current Steam review aggregates without inventing ratings."""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
import json
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from django.db import transaction
from django.utils import timezone

from .models import Game, SteamReviewSnapshot, SteamReviewSummary


STEAM_REVIEWS_ENDPOINT = "https://store.steampowered.com/appreviews/{appid}"


class SteamReviewFetchError(RuntimeError):
    """Report an invalid or unavailable Steam review response."""


@dataclass(frozen=True)
class SteamReviewAggregate:
    """Hold the validated fields used by the application and daily snapshots."""

    total_positive: int
    total_negative: int
    total_reviews: int
    positive_percentage: Decimal | None
    review_score: int | None
    review_score_description: str
    source_url: str


def build_review_url(appid, purchase_type="all", exclude_offtopic_activity=True):
    """Build a documented Steam review query with an explicit evidence scope."""
    params = {
        "json": 1,
        "filter": "all",
        "language": "all",
        "review_type": "all",
        "purchase_type": purchase_type,
        "num_per_page": 1,
        "filter_offtopic_activity": 1 if exclude_offtopic_activity else 0,
    }
    return f"{STEAM_REVIEWS_ENDPOINT.format(appid=appid)}?{urlencode(params)}"


def _non_negative_integer(summary, field_name):
    """Reject missing, Boolean, negative, or non-integral aggregate counts."""
    value = summary.get(field_name)
    if isinstance(value, bool):
        raise SteamReviewFetchError(f"Steam returned an invalid {field_name} value.")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise SteamReviewFetchError(f"Steam did not return {field_name}.") from exc
    if parsed < 0 or str(value).strip() not in {str(parsed), f"{parsed}.0"}:
        raise SteamReviewFetchError(f"Steam returned an invalid {field_name} value.")
    return parsed


def parse_review_response(payload, source_url):
    """Validate Steam's query summary before it can affect displayed evidence."""
    if not isinstance(payload, dict) or payload.get("success") != 1:
        raise SteamReviewFetchError("Steam did not report a successful response.")
    summary = payload.get("query_summary")
    if not isinstance(summary, dict):
        raise SteamReviewFetchError("Steam did not return a review summary.")

    positive = _non_negative_integer(summary, "total_positive")
    negative = _non_negative_integer(summary, "total_negative")
    total = _non_negative_integer(summary, "total_reviews")
    if total != positive + negative:
        raise SteamReviewFetchError(
            "Steam review totals were internally inconsistent; the response was not stored."
        )

    percentage = None
    if total:
        percentage = (
            Decimal(positive) * Decimal("100") / Decimal(total)
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    review_score = summary.get("review_score")
    try:
        review_score = int(review_score) if review_score is not None else None
    except (TypeError, ValueError) as exc:
        raise SteamReviewFetchError("Steam returned an invalid review score.") from exc

    return SteamReviewAggregate(
        total_positive=positive,
        total_negative=negative,
        total_reviews=total,
        positive_percentage=percentage,
        review_score=review_score,
        review_score_description=str(summary.get("review_score_desc") or "").strip()[:120],
        source_url=source_url,
    )


def fetch_review_aggregate(
    appid,
    *,
    purchase_type="all",
    exclude_offtopic_activity=True,
    timeout=15,
    retries=2,
    user_agent="SteamResearchPrototype/1.0",
):
    """Fetch one aggregate with bounded retries for transient upstream failures."""
    url = build_review_url(appid, purchase_type, exclude_offtopic_activity)
    request = Request(url, headers={"Accept": "application/json", "User-Agent": user_agent})
    for attempt in range(retries + 1):
        try:
            with urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
            return parse_review_response(payload, url)
        except HTTPError as exc:
            is_transient = exc.code == 429 or 500 <= exc.code < 600
            if not is_transient or attempt == retries:
                raise SteamReviewFetchError(f"Steam returned HTTP {exc.code}.") from exc
        except (URLError, TimeoutError, json.JSONDecodeError) as exc:
            if attempt == retries:
                raise SteamReviewFetchError(f"Steam review request failed: {exc}") from exc
        time.sleep(2**attempt)
    raise SteamReviewFetchError("Steam review request failed.")


@transaction.atomic
def store_review_aggregate(
    game,
    aggregate,
    *,
    purchase_type="all",
    exclude_offtopic_activity=True,
    fetched_at=None,
):
    """Update the live cache and the reproducible daily snapshot together."""
    fetched_at = fetched_at or timezone.now()
    values = {
        "total_positive": aggregate.total_positive,
        "total_negative": aggregate.total_negative,
        "total_reviews": aggregate.total_reviews,
        "positive_percentage": aggregate.positive_percentage,
        "review_score": aggregate.review_score,
        "review_score_description": aggregate.review_score_description,
        "purchase_type": purchase_type,
        "excludes_offtopic_activity": exclude_offtopic_activity,
        "fetched_at": fetched_at,
    }
    summary, _ = SteamReviewSummary.objects.update_or_create(
        game=game,
        defaults={**values, "source_url": aggregate.source_url},
    )
    SteamReviewSnapshot.objects.update_or_create(
        game=game,
        snapshot_date=timezone.localdate(fetched_at),
        purchase_type=purchase_type,
        excludes_offtopic_activity=exclude_offtopic_activity,
        defaults=values,
    )
    return summary


def review_summary_is_fresh(game, stale_hours=24):
    """Check freshness without treating a missing summary as a zero score."""
    summary = game.live_review_summary
    return bool(summary and summary.fetched_at >= timezone.now() - timedelta(hours=stale_hours))
