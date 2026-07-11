from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.exceptions import PermissionDenied
from django.db.models import Avg, Count, Q, Sum
from django.db.models.functions import TruncDate
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from .models import (
    ChurnPrediction,
    Game,
    GameTrendSnapshot,
    ModelEvaluationResult,
    PlayerGameInteraction,
    PlayerProfile,
    RecommendationResult,
)


def staff_required(view_func):
    return login_required(user_passes_test(lambda user: user.is_staff)(view_func))


def percent(value, total):
    if not total:
        return 0
    return min(100, round((float(value or 0) / float(total)) * 100, 1))


def chart_rows(rows, value_key="total", total=None):
    rows = list(rows)
    base = total if total is not None else sum(row.get(value_key) or 0 for row in rows)
    for row in rows:
        row["percent"] = percent(row.get(value_key) or 0, base)
    return rows


def scaled_rows(rows, value_key, output_key="bar_width"):
    rows = list(rows)
    max_value = max([float(row.get(value_key) or 0) for row in rows] or [0])
    for row in rows:
        row[output_key] = percent(row.get(value_key) or 0, max_value)
    return rows


def relative_time_label(value, reference=None):
    if not value:
        return "No activity"

    reference = reference or timezone.now()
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
    parts = [part for part in name.split() if part]
    initials = "".join(part[0] for part in parts[:2]).upper()
    return initials or "P"


def get_current_player(request):
    try:
        return request.user.player_profile
    except PlayerProfile.DoesNotExist as exc:
        raise PermissionDenied("This account does not have a player profile.") from exc


def dataset_reference_at():
    latest_interaction = (
        PlayerGameInteraction.objects.order_by("-occurred_at")
        .values_list("occurred_at", flat=True)
        .first()
    )
    return latest_interaction or timezone.now()


def aggregated_trends_context(player=None):
    latest_trend_date = (
        GameTrendSnapshot.objects.order_by("-date")
        .values_list("date", flat=True)
        .first()
    )
    reference_date = latest_trend_date or dataset_reference_at().date()
    thirty_days_ago = reference_date - timedelta(days=30)

    hot_games = (
        GameTrendSnapshot.objects.select_related("game")
        .filter(date__gte=thirty_days_ago)
        .values("game__title")
        .annotate(
            total_sessions=Sum("play_sessions"),
            total_players=Sum("unique_players"),
            total_playtime=Sum("total_playtime_minutes"),
            popularity=Avg("popularity_score"),
        )
        .order_by("-popularity")[:10]
    )

    genre_trends = (
        GameTrendSnapshot.objects.filter(date__gte=thirty_days_ago)
        .values("genre")
        .annotate(
            total_sessions=Sum("play_sessions"),
            total_players=Sum("unique_players"),
            popularity=Avg("popularity_score"),
        )
        .order_by("-popularity")[:10]
    )

    top_rated_games = Game.objects.order_by("-average_rating", "-popularity_score")[:10]

    similar_player_games = []
    if player and player.segment != PlayerProfile.Segment.UNKNOWN:
        similar_player_games = (
            Game.objects.filter(
                recommendations__player__segment=player.segment,
            )
            .exclude(recommendations__player=player)
            .values("title")
            .annotate(recommendation_count=Count("recommendations"))
            .order_by("-recommendation_count", "title")[:10]
        )

    return {
        "hot_games": hot_games,
        "genre_trends": genre_trends,
        "top_rated_games": top_rated_games,
        "similar_player_games": similar_player_games,
        "reference_date": reference_date,
    }


@login_required
def home(request):
    if request.user.is_staff:
        return redirect("admin_overview")
    return redirect("player_home")


@login_required
def player_home(request):
    player = get_current_player(request)
    recommendations = RecommendationResult.objects.filter(player=player).select_related("game")[:5]
    churn_prediction = ChurnPrediction.objects.filter(player=player).first()

    context = {
        "player": player,
        "recommendations": recommendations,
        "churn_prediction": churn_prediction,
        **aggregated_trends_context(player),
    }
    return render(request, "analytics/player/home.html", context)


@login_required
def player_games(request):
    player = None
    try:
        player = request.user.player_profile
    except PlayerProfile.DoesNotExist as exc:
        if not request.user.is_staff:
            raise PermissionDenied("This account does not have a player profile.") from exc

    games = list(Game.objects.order_by("-popularity_score", "title")[:100])
    recommendations = {}
    if player:
        recommendations = {
            recommendation.game_id: recommendation
            for recommendation in RecommendationResult.objects.filter(
                player=player,
                game_id__in=[game.id for game in games],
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
            "is_shared_catalogue": request.user.is_staff and player is None,
        },
    )


@login_required
def player_trends(request):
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
    player = get_current_player(request)
    interactions = PlayerGameInteraction.objects.filter(player=player).select_related("game")[:20]
    churn_prediction = ChurnPrediction.objects.filter(player=player).first()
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
def player_recommendations(request):
    player = get_current_player(request)
    recommendations = RecommendationResult.objects.filter(player=player).select_related("game")
    return render(
        request,
        "analytics/player/recommendations.html",
        {
            "player": player,
            "recommendations": recommendations,
        },
    )


@staff_required
def admin_overview(request):
    total_players = PlayerProfile.objects.count()
    total_games = Game.objects.count()
    total_interactions = PlayerGameInteraction.objects.count()
    total_recommendations = RecommendationResult.objects.count()
    reference_at = dataset_reference_at()
    active_since = reference_at - timedelta(days=30)
    active_players = (
        PlayerGameInteraction.objects.filter(occurred_at__gte=active_since)
        .values("player")
        .distinct()
        .count()
    )
    high_risk_players = ChurnPrediction.objects.filter(
        risk_level=ChurnPrediction.RiskLevel.HIGH
    ).count()
    avg_playtime = PlayerProfile.objects.aggregate(value=Avg("total_playtime_minutes"))["value"] or 0

    risk_distribution = chart_rows(
        ChurnPrediction.objects.values("risk_level")
        .annotate(total=Count("id"))
        .order_by("risk_level"),
        total=total_players,
    )
    segment_distribution = chart_rows(
        PlayerProfile.objects.values("segment")
        .annotate(total=Count("id"))
        .order_by("segment"),
        total=total_players,
    )
    trend_context = aggregated_trends_context()
    genre_chart = scaled_rows(trend_context["genre_trends"], "popularity")
    hot_game_chart = scaled_rows(trend_context["hot_games"], "popularity")
    top_genre = genre_chart[0]["genre"] if genre_chart else "N/A"

    activity_chart = list(
        PlayerGameInteraction.objects.filter(occurred_at__gte=active_since)
        .annotate(day=TruncDate("occurred_at"))
        .values("day")
        .annotate(sessions=Count("id"), players=Count("player", distinct=True))
        .order_by("day")
    )[-30:]
    max_sessions = max([row.get("sessions") or 0 for row in activity_chart] or [0])
    max_players = max([row.get("players") or 0 for row in activity_chart] or [0])
    for row in activity_chart:
        row["session_height"] = max(7, percent(row.get("sessions") or 0, max_sessions)) if max_sessions else 0
        row["player_height"] = max(7, percent(row.get("players") or 0, max_players)) if max_players else 0

    high_risk_preview = (
        ChurnPrediction.objects.filter(risk_level=ChurnPrediction.RiskLevel.HIGH)
        .select_related("player", "player__user")
        .order_by("-risk_score")[:5]
    )

    return render(
        request,
        "analytics/admin/overview.html",
        {
            "total_players": total_players,
            "total_games": total_games,
            "total_interactions": total_interactions,
            "total_recommendations": total_recommendations,
            "active_players": active_players,
            "active_rate": percent(active_players, total_players),
            "avg_playtime_hours": round(float(avg_playtime) / 60, 1),
            "high_risk_players": high_risk_players,
            "high_risk_rate": percent(high_risk_players, total_players),
            "top_genre": top_genre,
            "risk_distribution": risk_distribution,
            "segment_distribution": segment_distribution,
            "genre_chart": genre_chart,
            "hot_game_chart": hot_game_chart,
            "activity_chart": activity_chart,
            "high_risk_preview": high_risk_preview,
            "reference_at": reference_at,
        },
    )


@staff_required
def admin_players(request):
    query = request.GET.get("q", "").strip()
    players_qs = PlayerProfile.objects.select_related("user").order_by("-review_count", "display_name")
    if query:
        players_qs = players_qs.filter(
            Q(display_name__icontains=query)
            | Q(user__username__icontains=query)
            | Q(steam_id__icontains=query)
            | Q(segment__icontains=query)
        )

    players = list(players_qs[:120])
    total_players = PlayerProfile.objects.count()
    reference_at = dataset_reference_at()
    latest_churn = {}
    for prediction in ChurnPrediction.objects.filter(player__in=players).order_by("-generated_at"):
        latest_churn.setdefault(prediction.player_id, prediction)

    for player in players:
        player.initials = player_initials(player.display_name)
        player.playtime_hours = round((player.total_playtime_minutes or 0) / 60)
        player.last_active_label = relative_time_label(player.last_active_at, reference_at)
        player.latest_churn = latest_churn.get(player.id)
        player.risk_level = player.latest_churn.risk_level if player.latest_churn else "low"

    segment_distribution = chart_rows(
        PlayerProfile.objects.values("segment")
        .annotate(total=Count("id"))
        .order_by("segment"),
        total=total_players,
    )
    return render(
        request,
        "analytics/admin/players.html",
        {
            "players": players,
            "total_players": total_players,
            "segment_distribution": segment_distribution,
            "query": query,
        },
    )


@staff_required
def admin_player_detail(request, player_id):
    player = get_object_or_404(PlayerProfile, id=player_id)
    player.initials = player_initials(player.display_name)
    player.playtime_hours = round((player.total_playtime_minutes or 0) / 60)
    interactions = PlayerGameInteraction.objects.filter(player=player).select_related("game")[:50]
    recommendations = RecommendationResult.objects.filter(player=player).select_related("game")[:20]
    churn_prediction = ChurnPrediction.objects.filter(player=player).first()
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
    high_risk_players = (
        ChurnPrediction.objects.filter(risk_level=ChurnPrediction.RiskLevel.HIGH)
        .select_related("player", "player__user")
        .order_by("-risk_score")[:60]
    )
    total_predictions = ChurnPrediction.objects.count()
    risk_distribution = chart_rows(
        ChurnPrediction.objects.values("risk_level")
        .annotate(total=Count("id"), average_score=Avg("risk_score"))
        .order_by("risk_level"),
        total=total_predictions,
    )

    return render(
        request,
        "analytics/admin/churn.html",
        {
            "high_risk_players": high_risk_players,
            "risk_distribution": risk_distribution,
            "reference_at": dataset_reference_at(),
            "total_predictions": total_predictions,
        },
    )


@staff_required
def admin_model_evaluation(request):
    evaluations = list(ModelEvaluationResult.objects.order_by("model_name", "metric_name"))
    max_value = max([float(evaluation.metric_value or 0) for evaluation in evaluations] or [0])
    for evaluation in evaluations:
        evaluation.bar_width = percent(evaluation.metric_value, max_value)

    total_players = PlayerProfile.objects.count()
    total_predictions = ChurnPrediction.objects.count()
    segment_distribution = chart_rows(
        PlayerProfile.objects.values("segment")
        .annotate(total=Count("id"))
        .order_by("segment"),
        total=total_players,
    )
    risk_distribution = chart_rows(
        ChurnPrediction.objects.values("risk_level")
        .annotate(total=Count("id"))
        .order_by("risk_level"),
        total=total_predictions,
    )
    trend_context = aggregated_trends_context()
    genre_chart = scaled_rows(trend_context["genre_trends"], "popularity")[:6]
    reference_at = dataset_reference_at()
    active_since = reference_at - timedelta(days=30)
    activity_chart = list(
        PlayerGameInteraction.objects.filter(occurred_at__gte=active_since)
        .annotate(day=TruncDate("occurred_at"))
        .values("day")
        .annotate(sessions=Count("id"), players=Count("player", distinct=True))
        .order_by("day")
    )[-30:]
    max_sessions = max([row.get("sessions") or 0 for row in activity_chart] or [0])
    max_players = max([row.get("players") or 0 for row in activity_chart] or [0])
    for row in activity_chart:
        row["session_height"] = max(7, percent(row.get("sessions") or 0, max_sessions)) if max_sessions else 0
        row["player_height"] = max(7, percent(row.get("players") or 0, max_players)) if max_players else 0

    return render(
        request,
        "analytics/admin/model_evaluation.html",
        {
            "evaluations": evaluations,
            "segment_distribution": segment_distribution,
            "risk_distribution": risk_distribution,
            "genre_chart": genre_chart,
            "activity_chart": activity_chart,
        },
    )


