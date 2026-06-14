from django.urls import path

from . import views


urlpatterns = [
    path("", views.home, name="home"),
    path("home/", views.player_home, name="player_home"),
    path("games/", views.player_games, name="player_games"),
    path("trends/", views.player_trends, name="player_trends"),
    path("my-profile/", views.player_profile, name="player_profile"),
    path("my-recommendations/", views.player_recommendations, name="player_recommendations"),
    path("admin-tools/", views.admin_overview, name="admin_overview"),
    path("admin-tools/players/", views.admin_players, name="admin_players"),
    path("admin-tools/players/<int:player_id>/", views.admin_player_detail, name="admin_player_detail"),
    path("admin-tools/churn/", views.admin_churn_dashboard, name="admin_churn_dashboard"),
    path("admin-tools/model-evaluation/", views.admin_model_evaluation, name="admin_model_evaluation"),
]
