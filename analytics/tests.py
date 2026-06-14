from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import (
    ChurnPrediction,
    Game,
    GameTrendSnapshot,
    PlayerProfile,
    RecommendationResult,
)


class AccessControlTests(TestCase):
    def setUp(self):
        self.player_user = User.objects.create_user(
            username="player",
            password="testpass123",
        )
        self.admin_user = User.objects.create_user(
            username="admin",
            password="testpass123",
            is_staff=True,
        )
        self.player = PlayerProfile.objects.create(
            user=self.player_user,
            display_name="Player One",
            segment=PlayerProfile.Segment.EXPLORER,
            preferred_genres=["RPG", "Strategy"],
        )
        self.game = Game.objects.create(
            title="Test Game",
            genres=["RPG"],
            average_rating=Decimal("88.00"),
            popularity_score=Decimal("91.00"),
        )
        RecommendationResult.objects.create(
            player=self.player,
            game=self.game,
            match_score=Decimal("92.00"),
            reason="Matches your RPG preference.",
        )
        ChurnPrediction.objects.create(
            player=self.player,
            risk_level=ChurnPrediction.RiskLevel.LOW,
            risk_score=Decimal("18.00"),
            explanation=["Stable recent activity"],
        )
        GameTrendSnapshot.objects.create(
            game=self.game,
            date=timezone.now().date(),
            genre="RPG",
            unique_players=25,
            play_sessions=60,
            total_playtime_minutes=1800,
            average_rating=Decimal("88.00"),
            popularity_score=Decimal("91.00"),
        )

    def test_player_pages_are_available_to_player(self):
        self.client.force_login(self.player_user)

        urls = [
            reverse("player_home"),
            reverse("player_games"),
            reverse("player_trends"),
            reverse("player_profile"),
            reverse("player_recommendations"),
        ]

        for url in urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)

    def test_player_cannot_access_admin_pages(self):
        self.client.force_login(self.player_user)

        response = self.client.get(reverse("admin_players"))

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])

    def test_admin_home_redirects_to_admin_overview(self):
        self.client.force_login(self.admin_user)

        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("admin_overview"))
