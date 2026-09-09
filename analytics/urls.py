"""Public, player, and staff routes for the analytics application."""

from django.urls import path

from . import views


urlpatterns = [
    # Pages anyone can use.
    path("", views.home, name="home"),
    path("health/", views.health, name="health"),
    path("register/", views.register, name="register"),
    path("help/", views.public_help, name="public_help"),
    path("explore/", views.public_game_explorer, name="public_game_explorer"),
    # Personal pages for signed-in players.
    path("home/", views.player_home, name="player_home"),
    path("getting-started/", views.player_onboarding, name="player_onboarding"),
    path("games/", views.player_games, name="player_games"),
    path("games/<int:game_id>/", views.game_detail, name="game_detail"),
    path("trends/", views.player_trends, name="player_trends"),
    path("my-profile/", views.player_profile, name="player_profile"),
    path("my-settings/", views.player_settings, name="player_settings"),
    path("my-recommendations/", views.player_recommendations, name="player_recommendations"),
    path("my-library/", views.player_library, name="player_library"),
    path("my-recommendations/<int:delivery_id>/feedback/", views.recommendation_feedback, name="recommendation_feedback"),
    # Staff analysis and operations pages.
    path("admin-tools/", views.admin_overview, name="admin_overview"),
    path("admin-tools/concept-positioning/", views.concept_positioning, name="concept_positioning"),
    path("admin-tools/market-compare/", views.market_compare, name="market_compare"),
    path("admin-tools/evidence-quality/", views.evidence_quality, name="evidence_quality"),
    path("admin-tools/players/", views.admin_players, name="admin_players"),
    path("admin-tools/players/<int:player_id>/", views.admin_player_detail, name="admin_player_detail"),
    path("admin-tools/churn/", views.admin_churn_dashboard, name="admin_churn_dashboard"),
    path("admin-tools/model-evaluation/", views.admin_model_evaluation, name="admin_model_evaluation"),
]
