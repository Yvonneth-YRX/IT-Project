"""Operational promotion rules kept separate from exploratory model reporting."""

from django.conf import settings
from django.db.models import Count

from .models import AnalysisRun, PlayerProfile, RecommendationEvent


REQUIRED_OFFLINE_GATES = (
    "beats_global_popularity",
    "paired_ci_above_zero",
    "coverage_guardrail",
    "temporal_guardrail",
    "segment_guardrail",
)


def recommendation_serving_status():
    """Return a conservative decision for promoting Content V2 to visible traffic."""
    candidate = AnalysisRun.objects.filter(
        task_type="recommendation_evaluation",
        method_name="content_v2",
    ).first()
    gate_results = {}
    if candidate:
        candidate_metrics = candidate.metrics or {}
        stored_gates = candidate_metrics.get("deployment_gates") or (
            candidate_metrics.get("decision_summary", {}).get("deployment_gates", [])
        )
        gate_results = {
            row.get("name"): bool(row.get("passed"))
            for row in stored_gates
        }

    observed_events = RecommendationEvent.objects.filter(
        player__data_source__in=(
            PlayerProfile.DataSource.LOCAL,
            PlayerProfile.DataSource.STEAM_CONNECTED,
        ),
        model_name="content_v2",
        delivery__is_shadow=False,
    )
    event_counts = {
        row["event_type"]: row["total"]
        for row in observed_events.values("event_type").annotate(
            total=Count("delivery_id", distinct=True)
        )
    }
    impressions = event_counts.get(RecommendationEvent.EventType.IMPRESSION, 0)
    intent_events = sum(
        event_counts.get(event_type, 0)
        for event_type in (
            RecommendationEvent.EventType.DETAIL_VIEW,
            RecommendationEvent.EventType.FAVOURITE,
        )
    )
    gates = [
        {
            "name": "Current non-demo evaluation",
            "passed": bool(candidate and not candidate.data_version.startswith("demo-")),
        },
        *[
            {
                "name": name.replace("_", " ").title(),
                "passed": gate_results.get(name, False),
            }
            for name in REQUIRED_OFFLINE_GATES
        ],
        {
            "name": "Visible candidate impressions",
            "passed": impressions >= settings.MODEL_MIN_OBSERVED_IMPRESSIONS,
            "value": f"{impressions}/{settings.MODEL_MIN_OBSERVED_IMPRESSIONS}",
        },
        {
            "name": "Visible candidate intent events",
            "passed": intent_events >= settings.MODEL_MIN_OBSERVED_INTENT_EVENTS,
            "value": f"{intent_events}/{settings.MODEL_MIN_OBSERVED_INTENT_EVENTS}",
        },
    ]
    promoted = bool(candidate) and all(gate["passed"] for gate in gates)
    return {
        "candidate": candidate,
        "promoted": promoted,
        "serving_label": "Content V2" if promoted else "Catalogue recommendation mix",
        "status_label": "Approved for visible traffic" if promoted else "Fallback remains active",
        "gates": gates,
        "passed_count": sum(gate["passed"] for gate in gates),
        "gate_count": len(gates),
    }
