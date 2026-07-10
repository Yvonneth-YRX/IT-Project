from datetime import timedelta

from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.exceptions import PermissionDenied
from django.db.models import Avg, Count, Sum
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
    player = get_current_player(request)
    games = list(Game.objects.order_by("-popularity_score", "title")[:100])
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
    reference_at = dataset_reference_at()
    active_since = reference_at - timedelta(days=30)
    active_players = (
        PlayerGameInteraction.objects.filter(occurred_at__gte=active_since)
        .values("player")
        .distinct()
        .count()
    )

    risk_distribution = (
        ChurnPrediction.objects.values("risk_level")
        .annotate(total=Count("id"))
        .order_by("risk_level")
    )

    return render(
        request,
        "analytics/admin/overview.html",
        {
            "total_players": total_players,
            "total_games": total_games,
            "total_interactions": total_interactions,
            "active_players": active_players,
            "risk_distribution": risk_distribution,
            "reference_at": reference_at,
        },
    )


@staff_required
def admin_players(request):
    players = PlayerProfile.objects.select_related("user").order_by("display_name")
    return render(request, "analytics/admin/players.html", {"players": players})


@staff_required
def admin_player_detail(request, player_id):
    player = get_object_or_404(PlayerProfile, id=player_id)
    interactions = PlayerGameInteraction.objects.filter(player=player).select_related("game")[:50]
    recommendations = RecommendationResult.objects.filter(player=player).select_related("game")[:20]
    churn_prediction = ChurnPrediction.objects.filter(player=player).first()

    return render(
        request,
        "analytics/admin/player_detail.html",
        {
            "player": player,
            "interactions": interactions,
            "recommendations": recommendations,
            "churn_prediction": churn_prediction,
        },
    )


@staff_required
def admin_churn_dashboard(request):
    high_risk_players = (
        ChurnPrediction.objects.filter(risk_level=ChurnPrediction.RiskLevel.HIGH)
        .select_related("player", "player__user")
        .order_by("-risk_score")
    )
    risk_distribution = (
        ChurnPrediction.objects.values("risk_level")
        .annotate(total=Count("id"), average_score=Avg("risk_score"))
        .order_by("risk_level")
    )

    return render(
        request,
        "analytics/admin/churn.html",
        {
            "high_risk_players": high_risk_players,
            "risk_distribution": risk_distribution,
            "reference_at": dataset_reference_at(),
        },
    )


@staff_required
def admin_model_evaluation(request):
    evaluations = ModelEvaluationResult.objects.order_by("model_name", "metric_name")
    return render(
        request,
        "analytics/admin/model_evaluation.html",
        {"evaluations": evaluations},
    )
