import tempfile
import zipfile
from decimal import Decimal
from datetime import datetime, timedelta, timezone as dt_timezone
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models import Count
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from .models import (
    AnalysisRun,
    ConceptProject,
    Game,
    GameReview,
    ImportRun,
    InactivityOutcome,
    InactivityPrediction,
    PlayerGameInteraction,
    PlayerProfile,
    RecommendationDelivery,
    RecommendationEvent,
    SteamReviewSnapshot,
    SteamReviewSummary,
)
from .ml_experiments import (
    GameFeatures,
    InteractionRecord,
    build_leave_last_positive_cases,
    evaluate_recommendation_method,
    fit_kmeans_profiles,
    paired_bootstrap_difference,
    rank_recommendations,
)
from .model_policy import recommendation_serving_status
from .steam_reviews import (
    SteamReviewAggregate,
    SteamReviewFetchError,
    parse_review_response,
    store_review_aggregate,
)
from .views import assign_cluster_profile_labels, engagement_satisfaction_context


class SteamReviewEvidenceTests(TestCase):
    """Verify that live Steam evidence is validated and stored without score invention."""

    def setUp(self):
        self.game = Game.objects.create(steam_app_id=440, title="Test Game")

    def test_parse_uses_steam_positive_and_negative_counts(self):
        aggregate = parse_review_response(
            {
                "success": 1,
                "query_summary": {
                    "total_positive": 3,
                    "total_negative": 1,
                    "total_reviews": 4,
                    "review_score": 8,
                    "review_score_desc": "Very Positive",
                },
            },
            "https://store.steampowered.com/appreviews/440?json=1",
        )

        self.assertEqual(aggregate.positive_percentage, Decimal("75.00"))
        self.assertEqual(aggregate.total_negative, 1)

    def test_parse_rejects_inconsistent_totals(self):
        with self.assertRaises(SteamReviewFetchError):
            parse_review_response(
                {
                    "success": 1,
                    "query_summary": {
                        "total_positive": 3,
                        "total_negative": 1,
                        "total_reviews": 5,
                    },
                },
                "https://store.steampowered.com/appreviews/440?json=1",
            )

    def test_zero_reviews_are_missing_evidence_not_zero_percent(self):
        aggregate = parse_review_response(
            {
                "success": 1,
                "query_summary": {
                    "total_positive": 0,
                    "total_negative": 0,
                    "total_reviews": 0,
                },
            },
            "https://store.steampowered.com/appreviews/440?json=1",
        )

        self.assertIsNone(aggregate.positive_percentage)

    def test_store_updates_current_summary_and_daily_snapshot(self):
        aggregate = SteamReviewAggregate(
            total_positive=9,
            total_negative=1,
            total_reviews=10,
            positive_percentage=Decimal("90.00"),
            review_score=8,
            review_score_description="Very Positive",
            source_url="https://store.steampowered.com/appreviews/440?json=1",
        )

        store_review_aggregate(self.game, aggregate)
        store_review_aggregate(self.game, aggregate)

        self.assertEqual(SteamReviewSummary.objects.get(game=self.game).total_reviews, 10)
        self.assertEqual(SteamReviewSnapshot.objects.filter(game=self.game).count(), 1)

    @patch("analytics.management.commands.sync_steam_reviews.fetch_review_aggregate")
    def test_sync_command_records_provenance(self, fetch_review_aggregate_mock):
        fetch_review_aggregate_mock.return_value = SteamReviewAggregate(
            total_positive=9,
            total_negative=1,
            total_reviews=10,
            positive_percentage=Decimal("90.00"),
            review_score=8,
            review_score_description="Very Positive",
            source_url="https://store.steampowered.com/appreviews/440?json=1",
        )

        call_command("sync_steam_reviews", appid=[440], delay_ms=0)

        self.assertTrue(SteamReviewSummary.objects.filter(game=self.game).exists())
        run = ImportRun.objects.get(source_name="Steam official user review endpoint")
        self.assertEqual(run.rows_accepted, 1)
        self.assertEqual(run.status, "succeeded")

    @patch("analytics.management.commands.sync_steam_reviews.fetch_review_aggregate")
    def test_bounded_sync_prioritises_never_synced_games(self, fetch_review_aggregate_mock):
        """Prevent a small recurring batch from repeatedly selecting the same app IDs."""
        SteamReviewSummary.objects.create(
            game=self.game,
            total_positive=9,
            total_negative=1,
            total_reviews=10,
            positive_percentage=Decimal("90.00"),
            source_url="https://store.steampowered.com/appreviews/440?json=1",
            fetched_at=timezone.now() - timedelta(days=3),
        )
        missing_game = Game.objects.create(steam_app_id=999, title="Never Synced")
        fetch_review_aggregate_mock.return_value = SteamReviewAggregate(
            total_positive=4,
            total_negative=1,
            total_reviews=5,
            positive_percentage=Decimal("80.00"),
            review_score=7,
            review_score_description="Positive",
            source_url="https://store.steampowered.com/appreviews/999?json=1",
        )

        call_command("sync_steam_reviews", limit=1, stale_hours=0, delay_ms=0)

        self.assertEqual(fetch_review_aggregate_mock.call_args.args[0], missing_game.steam_app_id)


class SyntheticLocalAnalysisTests(TestCase):
    """Keep generated demo behaviour reproducible and internally identifiable."""

    def setUp(self):
        for index in range(10):
            game = Game.objects.create(
                steam_app_id=10000 + index,
                title=f"Current Game {index}",
                genres=["Strategy" if index % 2 else "Casual"],
            )
            SteamReviewSummary.objects.create(
                game=game,
                total_positive=80,
                total_negative=20,
                total_reviews=100,
                positive_percentage=Decimal("80.00"),
                source_url=f"https://store.steampowered.com/appreviews/{game.steam_app_id}?json=1",
            )

    def test_seed_command_separates_synthetic_local_observations(self):
        call_command(
            "seed_local_analysis",
            players=5,
            games=10,
            interactions_per_player=6,
            recommendations_per_player=4,
            seed=7,
            clear=True,
        )

        self.assertEqual(
            PlayerProfile.objects.filter(
                data_source=PlayerProfile.DataSource.SYNTHETIC_LOCAL
            ).count(),
            5,
        )
        self.assertGreaterEqual(GameReview.objects.filter(is_synthetic=True).count(), 25)
        self.assertLessEqual(GameReview.objects.filter(is_synthetic=True).count(), 30)
        interaction_total = PlayerGameInteraction.objects.filter(
            player__data_source=PlayerProfile.DataSource.SYNTHETIC_LOCAL
        ).count()
        review_total = GameReview.objects.filter(is_synthetic=True).count()
        # Every generated review now carries its preceding view, click and play
        # session. Checking the exact lifecycle avoids a stale upper bound that
        # would silently reject valid, richer histories.
        self.assertEqual(interaction_total, review_total * 4)
        for event_type in (
            PlayerGameInteraction.EventType.REVIEW,
            PlayerGameInteraction.EventType.VIEW,
            PlayerGameInteraction.EventType.CLICK,
            PlayerGameInteraction.EventType.PLAY_SESSION,
        ):
            self.assertEqual(
                PlayerGameInteraction.objects.filter(
                    player__data_source=PlayerProfile.DataSource.SYNTHETIC_LOCAL,
                    event_type=event_type,
                ).count(),
                review_total,
            )
        self.assertEqual(
            RecommendationDelivery.objects.filter(model_name="demo_hybrid_v1").count(),
            20,
        )
        self.assertGreaterEqual(
            RecommendationEvent.objects.filter(model_name="demo_hybrid_v1").count(),
            20,
        )
        self.assertFalse(
            RecommendationEvent.objects.filter(occurred_at__gt=timezone.now()).exists()
        )
        self.assertFalse(GameReview.objects.filter(is_synthetic=False).exists())

    def test_seed_command_builds_dense_player_histories(self):
        call_command(
            "seed_local_analysis",
            players=10,
            games=10,
            interactions_per_player=7,
            recommendations_per_player=3,
            seed=11,
            clear=True,
        )

        review_total = GameReview.objects.filter(is_synthetic=True).count()
        self.assertGreaterEqual(review_total, 50)
        self.assertLessEqual(review_total, 70)
        history_sizes = list(
            PlayerGameInteraction.objects.filter(
                player__data_source=PlayerProfile.DataSource.SYNTHETIC_LOCAL,
                event_type=PlayerGameInteraction.EventType.REVIEW,
            )
            .values("player_id")
            .annotate(total=Count("id"))
            .values_list("total", flat=True)
        )
        self.assertGreater(len(set(history_sizes)), 1)
        self.assertEqual(
            RecommendationDelivery.objects.filter(model_name="demo_hybrid_v1").count(),
            30,
        )
        self.assertEqual(
            PlayerProfile.objects.filter(
                data_source=PlayerProfile.DataSource.SYNTHETIC_LOCAL
            ).exclude(segment=PlayerProfile.Segment.UNKNOWN).count(),
            10,
        )

    def test_inactivity_prediction_command_records_reproducibility_and_rebuilds_labels(self):
        """Exercise the temporal prediction path rather than only its dashboard."""
        call_command(
            "seed_local_analysis",
            players=24,
            games=10,
            interactions_per_player=7,
            recommendations_per_player=3,
            seed=31,
            clear=True,
        )

        call_command(
            "run_inactivity_predictions",
            data_mode="demo",
            horizon_days=30,
            min_history=3,
        )
        run = AnalysisRun.objects.get(task_type="inactivity_risk_prediction")
        comparison = run.metrics["model_comparison"]

        self.assertEqual(run.parameters["min_history"], 3)
        self.assertEqual(run.parameters["comparison_threshold"], 0.5)
        self.assertEqual(run.parameters["threshold_policy"], "fixed common threshold; no held-out-window tuning")
        self.assertEqual(run.parameters["random_forest_parameters"]["n_estimators"], 250)
        self.assertNotIn("roc_auc", comparison["rule_baseline"])
        self.assertIn("roc_auc", comparison["calibrated_logistic"])
        self.assertIn("roc_auc", comparison["random_forest"])
        self.assertEqual(
            InactivityPrediction.objects.filter(analysis_run=run).count(),
            run.metrics["test_size"],
        )

        stale_snapshot = timezone.now() - timedelta(days=500)
        InactivityOutcome.objects.create(
            player=PlayerProfile.objects.filter(
                data_source=PlayerProfile.DataSource.SYNTHETIC_LOCAL
            ).order_by("id").first(),
            snapshot_at=stale_snapshot,
            horizon_days=30,
            is_inactive=False,
            is_synthetic=True,
        )
        call_command(
            "run_inactivity_predictions",
            data_mode="demo",
            horizon_days=30,
            min_history=3,
            rebuild_labels=True,
        )
        self.assertFalse(InactivityOutcome.objects.filter(snapshot_at=stale_snapshot).exists())

    def test_seed_command_keeps_a_named_cohort_separate(self):
        """Allow a new simulated batch to coexist with the baseline cohort."""
        call_command(
            "seed_local_analysis",
            players=5,
            games=10,
            interactions_per_player=6,
            recommendations_per_player=4,
            seed=23,
            cohort="sep-2026",
        )

        self.assertEqual(
            PlayerProfile.objects.filter(
                user__username__startswith="demo_sep-2026_player_",
            ).count(),
            5,
        )
        run = AnalysisRun.objects.get(data_version="demo-sep-2026-seed-23")
        self.assertEqual(run.parameters["cohort"], "sep-2026")

    def test_stability_command_compares_seeds_and_scales_without_creating_users(self):
        """Persist aggregate scenarios while leaving the operational demo cohort untouched."""
        call_command(
            "run_ml_stability",
            seeds="11,22",
            player_sizes="10,12",
            games=10,
            interactions_per_player=5,
            top_k=3,
            min_history=2,
            cluster_min_k=2,
            cluster_max_k=3,
        )

        run = AnalysisRun.objects.get(task_type="stability_evaluation")
        self.assertEqual(run.metrics["scenario_count"], 4)
        self.assertEqual(run.metrics["seed_count"], 2)
        self.assertEqual(set(run.metrics["by_size"]), {"10", "12"})
        self.assertEqual(run.parameters["execution_mode"], "in_memory_non_destructive")
        self.assertTrue(
            all("history_size_range" in row for row in run.metrics["scenarios"])
        )
        self.assertTrue(
            all("inactivity_days_range" in row for row in run.metrics["scenarios"])
        )
        self.assertFalse(PlayerProfile.objects.exists())


class AccessControlTests(TestCase):
    """Cover role boundaries, public access, and staff analytical workflows."""

    def setUp(self):
        """Create the shared users and records required by access tests."""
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
            last_active_at=timezone.now(),
        )
        self.game = Game.objects.create(
            title="Test Game",
            genres=["RPG"],
            average_rating=Decimal("88.00"),
            popularity_score=Decimal("91.00"),
        )
        RecommendationDelivery.objects.create(
            player=self.player,
            game=self.game,
            model_name="test_content",
            model_version="v1",
            rank_position=1,
            score=Decimal("92.00"),
            reason="Matches your RPG preference.",
        )
        PlayerGameInteraction.objects.create(
            player=self.player,
            game=self.game,
            event_type=PlayerGameInteraction.EventType.REVIEW,
            playtime_minutes=1800,
            is_recommended=True,
        )

    def test_player_pages_are_available_to_player(self):
        self.client.force_login(self.player_user)

        urls = [
            reverse("player_home"),
            reverse("player_games"),
            reverse("player_trends"),
            reverse("player_profile"),
            reverse("player_settings"),
            reverse("player_recommendations"),
            reverse("player_library"),
        ]

        for url in urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)

        self.assertEqual(
            RecommendationEvent.objects.filter(event_type="impression").count(),
            1,
        )
        profile_response = self.client.get(reverse("player_profile"))
        settings_response = self.client.get(reverse("player_settings"))
        self.assertNotContains(profile_response, 'id="id_display_name"')
        self.assertContains(settings_response, "Profile settings")
        self.assertContains(settings_response, 'class="account-settings-sidebar"')
        self.client.get(reverse("player_recommendations"))
        self.assertEqual(
            RecommendationEvent.objects.filter(event_type="impression").count(),
            1,
        )

    def test_player_can_update_identity_and_upload_avatar(self):
        """Persist editable identity fields without changing behavioural metrics."""
        image_bytes = BytesIO()
        Image.new("RGB", (32, 32), color=(89, 240, 168)).save(image_bytes, format="PNG")
        avatar = SimpleUploadedFile(
            "avatar.png",
            image_bytes.getvalue(),
            content_type="image/png",
        )
        original_review_count = self.player.review_count
        self.client.force_login(self.player_user)

        with tempfile.TemporaryDirectory() as media_root, self.settings(MEDIA_ROOT=media_root):
            response = self.client.post(
                reverse("player_settings"),
                {
                    "display_name": "Updated Player",
                    "email": "updated-player@example.com",
                    "bio": "Strategy games, deep systems and cooperative adventures.",
                    "avatar": avatar,
                },
            )
            self.player.refresh_from_db()
            self.player_user.refresh_from_db()

            self.assertRedirects(response, reverse("player_settings"))
            self.assertEqual(self.player.display_name, "Updated Player")
            self.assertEqual(self.player_user.email, "updated-player@example.com")
            self.assertEqual(
                self.player.bio,
                "Strategy games, deep systems and cooperative adventures.",
            )
            self.assertTrue(self.player.avatar.name.endswith("avatar.png"))
            self.assertEqual(self.player.review_count, original_review_count)

            avatar_path = Path(self.player.avatar.path)
            remove_response = self.client.post(
                reverse("player_settings"),
                {
                    "display_name": "Updated Player",
                    "email": "updated-player@example.com",
                    "bio": "Strategy games, deep systems and cooperative adventures.",
                    "remove_avatar": "on",
                },
            )
            self.player.refresh_from_db()

            self.assertRedirects(remove_response, reverse("player_settings"))
            self.assertFalse(self.player.avatar)
            self.assertFalse(avatar_path.exists())

    def test_player_can_record_feedback_only_for_own_visible_delivery(self):
        self.client.force_login(self.player_user)
        self.client.get(reverse("player_recommendations"))
        delivery = RecommendationDelivery.objects.get(
            player=self.player,
            model_name="catalogue_recommendation_mix",
        )

        response = self.client.post(
            reverse("recommendation_feedback", args=[delivery.id]),
            {"event_type": "favourite"},
        )
        self.client.post(
            reverse("recommendation_feedback", args=[delivery.id]),
            {"event_type": "favourite"},
        )

        self.assertRedirects(response, reverse("player_recommendations"))
        self.assertTrue(
            RecommendationEvent.objects.filter(
                delivery=delivery,
                event_type="favourite",
            ).exists()
        )
        self.assertTrue(
            PlayerGameInteraction.objects.filter(
                player=self.player,
                game=self.game,
                event_type=PlayerGameInteraction.EventType.FAVOURITE,
            ).exists()
        )
        self.assertEqual(
            RecommendationEvent.objects.filter(
                delivery=delivery,
                event_type="favourite",
            ).count(),
            1,
        )
        self.assertEqual(
            PlayerGameInteraction.objects.filter(
                player=self.player,
                game=self.game,
                event_type=PlayerGameInteraction.EventType.FAVOURITE,
            ).count(),
            1,
        )

    def test_library_shows_saved_and_dismissed_games_as_one_current_state(self):
        """A player's latest explicit choice should drive both library views."""
        self.client.force_login(self.player_user)
        self.client.get(reverse("player_recommendations"))
        delivery = RecommendationDelivery.objects.get(
            player=self.player,
            model_name="catalogue_recommendation_mix",
        )

        self.client.post(
            reverse("recommendation_feedback", args=[delivery.id]),
            {"event_type": "favourite"},
        )
        saved_page = self.client.get(reverse("player_library"), {"status": "saved"})

        self.assertContains(saved_page, self.game.title)
        self.assertEqual(saved_page.context["saved_count"], 1)
        self.assertEqual(saved_page.context["dismissed_count"], 0)

        response = self.client.post(
            reverse("recommendation_feedback", args=[delivery.id]),
            {"event_type": "dismiss", "return_to": "library"},
        )
        dismissed_page = self.client.get(
            reverse("player_library"),
            {"status": "dismissed"},
        )
        recommendations = self.client.get(reverse("player_recommendations"))

        self.assertRedirects(
            response,
            f'{reverse("player_library")}?status=dismissed',
        )
        self.assertEqual(dismissed_page.context["saved_count"], 0)
        self.assertEqual(dismissed_page.context["dismissed_count"], 1)
        self.assertContains(dismissed_page, self.game.title)
        self.assertNotContains(recommendations, self.game.title)
        self.assertFalse(
            PlayerGameInteraction.objects.filter(
                player=self.player,
                game=self.game,
                event_type=PlayerGameInteraction.EventType.FAVOURITE,
            ).exists()
        )
        self.assertEqual(
            RecommendationEvent.objects.filter(
                delivery=delivery,
                event_type=RecommendationEvent.EventType.FAVOURITE,
            ).count(),
            1,
        )
        self.assertEqual(
            RecommendationEvent.objects.filter(
                delivery=delivery,
                event_type=RecommendationEvent.EventType.DISMISS,
            ).count(),
            1,
        )

    def test_library_does_not_expose_another_players_choices(self):
        """Personal library pages must remain scoped to the signed-in profile."""
        other_user = User.objects.create_user(username="other-player")
        other_player = PlayerProfile.objects.create(
            user=other_user,
            display_name="Other Player",
        )
        other_game = Game.objects.create(title="Other Player Secret Game")
        other_delivery = RecommendationDelivery.objects.create(
            player=other_player,
            game=other_game,
            model_name="test_content",
            model_version="v1",
            rank_position=1,
            score=Decimal("80.00"),
        )
        RecommendationEvent.objects.create(
            delivery=other_delivery,
            player=other_player,
            game=other_game,
            event_type=RecommendationEvent.EventType.FAVOURITE,
            model_name="test_content",
            model_version="v1",
            rank_position=1,
        )
        self.client.force_login(self.player_user)

        response = self.client.get(reverse("player_library"))

        self.assertNotContains(response, other_game.title)

    def test_game_detail_preferences_feed_the_library_and_recommendation_filter(self):
        """Direct game-detail choices should use the same preference state as cards."""
        self.client.force_login(self.player_user)
        detail_url = reverse("game_detail", args=[self.game.id])

        save_response = self.client.post(
            detail_url,
            {"action": "preference", "event_type": "favourite"},
        )
        saved_library = self.client.get(reverse("player_library"))

        self.assertRedirects(save_response, detail_url)
        self.assertContains(saved_library, self.game.title)
        self.assertTrue(
            PlayerGameInteraction.objects.filter(
                player=self.player,
                game=self.game,
                event_type=PlayerGameInteraction.EventType.FAVOURITE,
            ).exists()
        )

        dismiss_response = self.client.post(
            detail_url,
            {"action": "preference", "event_type": "dismiss"},
        )
        recommendations = self.client.get(reverse("player_recommendations"))

        self.assertRedirects(dismiss_response, detail_url)
        self.assertTrue(
            RecommendationEvent.objects.filter(
                player=self.player,
                game=self.game,
                event_type=RecommendationEvent.EventType.FAVOURITE,
            ).exists()
        )
        self.assertTrue(
            RecommendationEvent.objects.filter(
                player=self.player,
                game=self.game,
                event_type=RecommendationEvent.EventType.DISMISS,
            ).exists()
        )
        self.assertEqual(
            RecommendationEvent.objects.filter(
                player=self.player,
                game=self.game,
            ).order_by("-occurred_at", "-id").first().event_type,
            RecommendationEvent.EventType.DISMISS,
        )
        self.assertNotIn(
            self.game.id,
            [recommendation.game_id for recommendation in recommendations.context["recommendations"]],
        )

    def test_base_layout_exposes_persistent_theme_switch(self):
        self.client.force_login(self.player_user)

        response = self.client.get(reverse("player_home"))

        self.assertContains(response, "data-theme-toggle")
        self.assertContains(response, 'localStorage.getItem("sgi-theme")')

    def test_catalogue_and_recommendation_cards_link_to_game_detail(self):
        """Ensure both player discovery routes expose the shared detail page."""
        self.client.force_login(self.player_user)

        catalogue = self.client.get(reverse("player_games"))
        recommendations = self.client.get(reverse("player_recommendations"))
        detail_url = reverse("game_detail", args=[self.game.id])

        self.assertContains(catalogue, detail_url)
        self.assertContains(recommendations, detail_url)
        self.assertNotContains(
            catalogue,
            "Explore this title as part of the broader Steam 2025 catalogue.",
        )

    def test_game_catalogue_uses_ninety_items_per_page(self):
        """Keep each three-column catalogue page to thirty complete rows."""
        Game.objects.bulk_create(
            [Game(title=f"Catalogue Game {index}") for index in range(100)]
        )
        self.client.force_login(self.player_user)

        first_page = self.client.get(reverse("player_games"))
        second_page = self.client.get(reverse("player_games"), {"page": 2})

        self.assertEqual(len(first_page.context["games"]), 90)
        self.assertEqual(len(second_page.context["games"]), 11)
        self.assertEqual(first_page.context["paginator"].count, 101)
        self.assertContains(first_page, "Catalogue directory")
        self.assertContains(first_page, "Page 1 of 2")
        self.assertContains(second_page, "Page 2 of 2")

    def test_game_catalogue_filters_common_genres_and_keeps_the_filter_in_links(self):
        """Limit catalogue cards to the selected common genre."""
        strategy_game = Game.objects.create(
            title="Strategy Catalogue Game",
            genres=["Strategy", "Indie"],
        )
        Game.objects.create(title="Casual Catalogue Game", genres=["Casual"])
        self.client.force_login(self.player_user)

        response = self.client.get(
            reverse("player_games"),
            {"genre": "Strategy"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_genre"], "Strategy")
        self.assertContains(response, strategy_game.title)
        self.assertNotContains(response, "Casual Catalogue Game")
        self.assertContains(response, "genre=Strategy")
        self.assertContains(response, "<span>Steam positive</span>", html=True)
        self.assertContains(response, "<span>Steam reviews</span>", html=True)

    def test_player_can_create_and_update_one_game_review(self):
        """Keep one editable review per player and game."""
        self.client.force_login(self.player_user)
        detail_url = reverse("game_detail", args=[self.game.id])

        create_response = self.client.post(
            detail_url,
            {
                "rating": 4,
                "comment": "The progression system makes exploration rewarding.",
            },
        )
        update_response = self.client.post(
            detail_url,
            {
                "rating": 5,
                "comment": "The progression and world design remain consistently strong.",
            },
        )

        self.assertRedirects(create_response, detail_url)
        self.assertRedirects(update_response, detail_url)
        self.assertEqual(GameReview.objects.filter(user=self.player_user, game=self.game).count(), 1)
        review = GameReview.objects.get(user=self.player_user, game=self.game)
        self.assertEqual(review.rating, 5)
        self.assertIs(review.is_recommended, True)
        review_interaction = PlayerGameInteraction.objects.get(
            external_review_id=f"local-review:{review.id}"
        )
        self.assertEqual(review_interaction.player, self.player)
        self.assertEqual(review_interaction.rating, Decimal("5"))
        self.assertIs(review_interaction.is_recommended, True)

    def test_player_can_delete_review_and_linked_interaction(self):
        """Keep the review display and analytical fact table consistent on deletion."""
        self.client.force_login(self.player_user)
        detail_url = reverse("game_detail", args=[self.game.id])
        self.client.post(
            detail_url,
            {"rating": 2, "comment": "This review will be removed after testing."},
        )
        review = GameReview.objects.get(user=self.player_user, game=self.game)

        response = self.client.post(detail_url, {"action": "delete"})

        self.assertRedirects(response, detail_url)
        self.assertFalse(GameReview.objects.filter(id=review.id).exists())
        self.assertFalse(
            PlayerGameInteraction.objects.filter(
                external_review_id=f"local-review:{review.id}"
            ).exists()
        )

    def test_rating_derives_sentiment_and_neutral_is_excluded_from_percentage(self):
        """Map 1-2 to negative, 3 to neutral, and 4-5 to positive."""
        neutral_user = User.objects.create_user(username="neutral", password="testpass123")
        negative_user = User.objects.create_user(username="negative", password="testpass123")
        positive = GameReview.objects.create(
            user=self.player_user,
            game=self.game,
            rating=5,
            comment="A strongly positive review for this game.",
        )
        neutral = GameReview.objects.create(
            user=neutral_user,
            game=self.game,
            rating=3,
            comment="A mixed experience with strengths and weaknesses.",
        )
        negative = GameReview.objects.create(
            user=negative_user,
            game=self.game,
            rating=2,
            comment="A negative experience that I cannot recommend.",
        )

        self.client.force_login(self.player_user)
        response = self.client.get(reverse("game_detail", args=[self.game.id]))

        self.assertIs(positive.is_recommended, True)
        self.assertIsNone(neutral.is_recommended)
        self.assertIs(negative.is_recommended, False)
        self.assertEqual(response.context["review_summary"]["recommended_percent"], 50.0)
        self.assertEqual(response.context["review_summary"]["neutral"], 1)
        self.assertNotContains(response, "Neutral ratings are excluded")
        self.assertNotContains(
            response,
            "You may write one review for this game and update it later.",
        )

    def test_game_detail_explains_current_steam_review_evidence(self):
        """Present Steam opinion separately with its sample size and meaning."""
        self.game.steam_app_id = 440
        self.game.save(update_fields=["steam_app_id"])
        SteamReviewSummary.objects.create(
            game=self.game,
            total_positive=900,
            total_negative=100,
            total_reviews=1000,
            positive_percentage=Decimal("90.00"),
            review_score=8,
            review_score_description="Very Positive",
            source_url="https://store.steampowered.com/appreviews/440",
        )
        self.client.force_login(self.player_user)

        response = self.client.get(reverse("game_detail", args=[self.game.id]))

        self.assertContains(response, "What the current result means")
        self.assertContains(response, "Strong positive consensus")
        self.assertContains(response, "Large review sample")
        self.assertContains(response, "Current cache")
        self.assertNotContains(response, "It does not measure sales")
        self.assertContains(response, "A second daily snapshot is needed before direction")
        self.assertContains(response, "View reviews on Steam")

    def test_admin_can_read_reviews_but_cannot_submit_one(self):
        """Enforce the read-only review boundary for staff accounts."""
        GameReview.objects.create(
            user=self.player_user,
            game=self.game,
            rating=4,
            comment="A detailed and useful player review.",
        )
        self.client.force_login(self.admin_user)
        detail_url = reverse("game_detail", args=[self.game.id])

        get_response = self.client.get(detail_url)
        post_response = self.client.post(
            detail_url,
            {
                "rating": 5,
                "comment": "Staff should not be able to publish this review.",
            },
        )

        self.assertEqual(get_response.status_code, 200)
        self.assertContains(get_response, "Administrator access is read-only")
        self.assertContains(get_response, "A detailed and useful player review.")
        self.assertNotContains(get_response, "Publish review")
        self.assertEqual(post_response.status_code, 403)
        self.assertFalse(GameReview.objects.filter(user=self.admin_user).exists())

    def test_game_detail_paginates_player_reviews_ten_per_page(self):
        """Keep the full community summary while rendering ten review cards per page."""
        for index in range(12):
            reviewer = User.objects.create_user(username=f"reviewer-{index}")
            GameReview.objects.create(
                user=reviewer,
                game=self.game,
                rating=4,
                comment=f"Paginated community review number {index}.",
            )
        self.client.force_login(self.player_user)
        detail_url = reverse("game_detail", args=[self.game.id])

        first_page = self.client.get(detail_url)
        second_page = self.client.get(detail_url, {"review_page": 2})

        self.assertEqual(first_page.context["review_summary"]["total"], 12)
        self.assertEqual(len(first_page.context["reviews"]), 10)
        self.assertEqual(len(second_page.context["reviews"]), 2)
        self.assertContains(first_page, "Community reviews")
        self.assertContains(first_page, "Page 1 of 2")
        self.assertContains(second_page, "Page 2 of 2")
        self.assertContains(first_page, "review_page=2#player-reviews")

    def test_recommendation_detail_visit_records_feedback(self):
        """Record a detail view only when the delivery belongs to the player and game."""
        self.client.force_login(self.player_user)
        self.client.get(reverse("player_recommendations"))
        delivery = RecommendationDelivery.objects.get(
            player=self.player,
            model_name="catalogue_recommendation_mix",
        )

        response = self.client.get(
            reverse("game_detail", args=[self.game.id]),
            {"delivery": delivery.id},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            RecommendationEvent.objects.filter(
                delivery=delivery,
                event_type=RecommendationEvent.EventType.DETAIL_VIEW,
            ).exists()
        )

    def test_player_cannot_access_admin_pages(self):
        self.client.force_login(self.player_user)

        response = self.client.get(reverse("admin_players"))

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])

    @override_settings(ANALYTICS_DATA_MODE="demo")
    def test_player_research_uses_filters_and_twenty_five_row_pages(self):
        """Keep the audience directory compact while preserving useful comparison controls."""
        users = [User(username=f"generated-{index}") for index in range(26)]
        User.objects.bulk_create(users)
        generated_users = list(
            User.objects.filter(username__startswith="generated-").order_by("username")
        )
        PlayerProfile.objects.bulk_create(
            [
                PlayerProfile(
                    user=user,
                    display_name=f"Generated Player {index:02d}",
                    data_source=PlayerProfile.DataSource.SYNTHETIC_LOCAL,
                    segment=(
                        PlayerProfile.Segment.EXPLORER
                        if index % 2 == 0
                        else PlayerProfile.Segment.CASUAL
                    ),
                    positive_rate=Decimal("80.00") if index % 3 == 0 else Decimal("30.00"),
                    review_count=30 - index,
                    total_playtime_minutes=600 + index,
                )
                for index, user in enumerate(generated_users)
            ]
        )
        self.client.force_login(self.admin_user)

        first_page = self.client.get(reverse("admin_players"))
        filtered = self.client.get(
            reverse("admin_players"),
            {"segment": "explorer", "sentiment": "positive", "sort": "name"},
        )

        self.assertEqual(len(first_page.context["players"]), 25)
        self.assertEqual(first_page.context["player_page"].paginator.num_pages, 2)
        self.assertContains(first_page, "Player audience explorer")
        self.assertNotContains(first_page, "lovable-player-card")
        self.assertEqual(filtered.context["total_players"], 5)
        self.assertTrue(
            all(player.segment == PlayerProfile.Segment.EXPLORER for player in filtered.context["players"])
        )
        self.assertTrue(
            all(player.positive_rate >= 70 for player in filtered.context["players"])
        )

    def test_admin_home_redirects_to_admin_overview(self):
        self.client.force_login(self.admin_user)

        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("admin_overview"))

    def test_admin_overview_uses_consistent_market_metric_labels(self):
        """Keep catalogue labels aligned with their values and evidence source."""
        self.game.price = Decimal("20.00")
        self.game.average_rating = Decimal("80.00")
        self.game.genres = ["RPG", "Strategy"]
        self.game.save(update_fields=["price", "average_rating", "genres"])
        self.client.force_login(self.admin_user)

        response = self.client.get(reverse("admin_overview"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Steam Coverage")
        self.assertContains(response, "Weighted Positive Share")
        self.assertContains(response, "Strongest Current Reception")
        self.assertContains(response, "System User Analysis")
        self.assertContains(response, "System Users vs Steam Aggregate")
        self.assertNotContains(response, "Recent Synchronisation Runs")
        self.assertNotContains(response, "Synthetic observations")
        self.assertNotContains(response, "Do not cite as a finding")
        self.assertNotContains(response, "Imported Review Evidence")
        self.assertNotContains(response, "Imported Player Genre Preferences")
        self.assertNotContains(response, "Imported Activity Evidence")
        self.assertNotContains(response, "Exploratory Disengagement-risk Signals")

    @override_settings(ANALYTICS_DATA_MODE="observed")
    def test_generated_accounts_are_excluded_from_observed_user_dashboards(self):
        """Keep generated development records out of normal user reporting."""
        generated_user = User.objects.create_user(
            username="generated-dashboard-user",
            password="testpass123",
        )
        PlayerProfile.objects.create(
            user=generated_user,
            display_name="Generated Dashboard User",
            data_source=PlayerProfile.DataSource.SYNTHETIC_LOCAL,
        )
        GameReview.objects.create(
            user=generated_user,
            game=self.game,
            rating=5,
            comment="Generated dashboard review record.",
            is_synthetic=True,
        )
        self.client.force_login(self.admin_user)

        overview = self.client.get(reverse("admin_overview"))
        inactivity = self.client.get(reverse("admin_churn_dashboard"))

        self.assertEqual(overview.context["system_players"], 1)
        self.assertEqual(overview.context["system_review_summary"]["total"], 0)
        self.assertEqual(inactivity.context["system_profile_count"], 1)
        self.assertNotContains(overview, "Generated Dashboard User")
        self.assertNotContains(inactivity, "Generated Dashboard User")

    def test_descriptive_research_sections_are_on_their_subject_pages(self):
        """Keep descriptive evidence separate from trained-model evidence."""
        self.client.force_login(self.admin_user)

        players_response = self.client.get(reverse("admin_players"))
        inactivity_response = self.client.get(reverse("admin_churn_dashboard"))

        self.assertContains(players_response, "Rule-based Player Profile Segments")
        self.assertNotContains(players_response, "this is not the K-Means model")
        self.assertContains(inactivity_response, "System User Activity Status")
        self.assertContains(inactivity_response, "Daily Recommendation Activity")
        self.assertContains(inactivity_response, "System Review Sentiment")
        self.assertContains(inactivity_response, "Users Requiring Review")
        self.assertNotContains(inactivity_response, "model predictions")

    def test_prediction_dashboard_uses_all_predictions_and_marks_rule_auc_unavailable(self):
        """Keep the summary denominator separate from the compact top-risk table."""
        run = AnalysisRun.objects.create(
            task_type="inactivity_risk_prediction",
            method_name="logistic_regression",
            metrics={
                "model_comparison": {
                    "rule_baseline": {"f1": 0.3},
                    "calibrated_logistic": {"f1": 0.2, "roc_auc": 0.8},
                    "random_forest": {"f1": 0.25, "roc_auc": 0.75},
                },
            },
        )
        for index in range(25):
            user = User.objects.create_user(username=f"prediction-profile-{index}")
            profile = PlayerProfile.objects.create(
                user=user,
                display_name=f"Prediction Profile {index}",
                data_source=PlayerProfile.DataSource.LOCAL,
            )
            risk_level = "high" if index < 5 else "medium" if index < 15 else "low"
            InactivityPrediction.objects.create(
                player=profile,
                analysis_run=run,
                probability=Decimal("0.80") if risk_level == "high" else Decimal("0.50"),
                risk_level=risk_level,
            )

        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("admin_churn_dashboard"))
        risk_totals = {row["key"]: row["total"] for row in response.context["prediction_risk_rows"]}
        rule_row = response.context["prediction_model_rows"][0]

        self.assertEqual(response.context["risk_donut"]["total"], 25)
        self.assertEqual(risk_totals, {"high": 5, "medium": 10, "low": 10})
        self.assertEqual(len(response.context["prediction_rows"]), 20)
        self.assertFalse(rule_row["has_auc"])
        self.assertIsNone(rule_row["auc"])
        self.assertContains(response, "N/A")

    def test_public_pages_are_available_without_authentication(self):
        for url_name in ["home", "health", "register", "public_help", "public_game_explorer", "login"]:
            with self.subTest(url_name=url_name):
                response = self.client.get(reverse(url_name))
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, self.player.steam_id or "never-present")
                self.assertNotContains(response, "Matches your RPG preference.")

    def test_anonymous_visitor_can_open_public_game_details_without_personal_controls(self):
        """Public catalogue cards should lead to read-only game evidence for visitors."""
        detail_url = reverse("game_detail", args=[self.game.id])
        GameReview.objects.create(
            user=self.player_user,
            game=self.game,
            rating=4,
            comment="This local review must remain behind the sign-in boundary.",
        )

        explorer_response = self.client.get(reverse("public_game_explorer"))
        detail_response = self.client.get(detail_url)

        self.assertEqual(detail_response.status_code, 200)
        self.assertContains(explorer_response, detail_url)
        self.assertContains(detail_response, "Explore games")
        self.assertContains(detail_response, self.game.title)
        self.assertContains(detail_response, "Sign in to view local reviews")
        self.assertNotContains(detail_response, "Player One")
        self.assertNotContains(detail_response, "This local review must remain behind the sign-in boundary.")
        self.assertNotContains(detail_response, "Publish review")
        self.assertNotContains(detail_response, "Your library")

        post_response = self.client.post(
            detail_url,
            {"action": "preference", "event_type": "favourite"},
        )
        self.assertRedirects(post_response, f"{reverse('login')}?next={detail_url}")

    def test_public_landing_uses_catalogue_aggregates_and_game_navigation(self):
        """Build the animated landing experience from public game evidence only."""
        SteamReviewSummary.objects.create(
            game=self.game,
            total_positive=90,
            total_negative=10,
            total_reviews=100,
            positive_percentage=Decimal("90.00"),
            source_url="https://store.steampowered.com/appreviews/1",
        )

        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["public_game_count"], 1)
        self.assertEqual(response.context["public_synced_count"], 1)
        self.assertEqual(response.context["public_review_count"], 100)
        self.assertEqual(response.context["public_positive_rate"], 90.0)
        self.assertContains(response, "Find the signal behind every game")
        self.assertContains(response, "Interactive genre map")
        self.assertContains(response, "Test Game")
        self.assertNotContains(response, "Player One")

    def test_registration_creates_only_an_ordinary_local_player(self):
        response = self.client.post(
            reverse("register"),
            {
                "username": "new_player",
                "email": "new-player@example.com",
                "display_name": "New Player",
                "password1": "Distinct-Player-Pass-8391",
                "password2": "Distinct-Player-Pass-8391",
            },
        )

        user = User.objects.get(username="new_player")
        self.assertRedirects(response, reverse("player_onboarding"))
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertEqual(user.player_profile.data_source, PlayerProfile.DataSource.LOCAL)
        self.assertEqual(user.player_profile.display_name, "New Player")

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_password_reset_sends_a_time_limited_link(self):
        self.player_user.email = "player@example.com"
        self.player_user.save(update_fields=["email"])

        response = self.client.post(
            reverse("password_reset"),
            {"email": "player@example.com"},
        )

        self.assertRedirects(response, reverse("password_reset_done"))
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(
            message.subject,
            "Action required: reset your Steam Game Intelligence password",
        )
        self.assertIn("/accounts/reset/", message.body)
        self.assertIn("can be used only once", message.body)
        self.assertEqual(len(message.alternatives), 1)
        html_body, content_type = message.alternatives[0]
        self.assertEqual(content_type, "text/html")
        self.assertIn("Reset password", html_body)
        self.assertIn("can be used only once", html_body)

    def test_onboarding_separates_declared_genres_from_inferred_preferences(self):
        self.client.force_login(self.player_user)

        invalid = self.client.post(
            reverse("player_onboarding"),
            {"genres": ["RPG", "Strategy"]},
        )
        self.assertEqual(invalid.status_code, 200)
        self.player.refresh_from_db()
        self.assertEqual(self.player.declared_genres, [])

        response = self.client.post(
            reverse("player_onboarding"),
            {"genres": ["RPG", "Strategy", "Adventure"]},
        )
        self.assertRedirects(response, reverse("player_games"))
        self.player.refresh_from_db()
        self.assertEqual(
            self.player.declared_genres,
            ["RPG", "Strategy", "Adventure"],
        )
        self.assertEqual(self.player.preferred_genres, ["RPG", "Strategy"])
        self.assertIsNotNone(self.player.onboarding_completed_at)

    def test_public_game_explorer_filters_catalogue_without_exposing_player_data(self):
        response = self.client.get(
            reverse("public_game_explorer"),
            {"genre": "RPG", "max_price": "20"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Test Game")
        self.assertNotContains(response, "Player One")
        self.assertNotContains(response, "not verified sales")

    def test_concept_positioning_requires_staff_and_returns_explainable_matches(self):
        player_response = self.client.get(
            reverse("concept_positioning"),
            {"genres": "RPG", "price": "20"},
        )
        self.assertEqual(player_response.status_code, 302)
        self.client.force_login(self.admin_user)
        response = self.client.get(
            reverse("concept_positioning"),
            {"name": "New RPG", "genres": "RPG", "price": "20"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Test Game")
        self.assertContains(response, "Shared genres")
        self.assertNotContains(response, "not a trained success model")

    def test_anonymous_protected_page_redirects_with_safe_next(self):
        target = reverse("player_games")

        response = self.client.get(target)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"],
            f"{reverse('login')}?next={target}",
        )

    def test_login_returns_to_authorised_destination(self):
        target = reverse("player_games")

        response = self.client.post(
            reverse("login"),
            {
                "username": "player",
                "password": "testpass123",
                "next": target,
            },
        )

        self.assertRedirects(response, target, fetch_redirect_response=False)

    def test_login_rejects_unsafe_external_next_destination(self):
        response = self.client.post(
            reverse("login"),
            {
                "username": "player",
                "password": "testpass123",
                "next": "https://malicious.example/collect",
            },
        )

        self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)

    def test_game_cover_uses_imported_url_and_appid_fallback(self):
        imported_cover = "https://cdn.example.test/game-cover.jpg"
        self.game.steam_app_id = 1234
        self.game.cover_image_url = imported_cover
        self.game.save(update_fields=["steam_app_id", "cover_image_url"])
        fallback_game = Game.objects.create(
            steam_app_id=5678,
            title="Fallback Cover Game",
        )

        self.assertEqual(self.game.cover_url, imported_cover)
        self.assertEqual(
            fallback_game.cover_url,
            "https://shared.akamai.steamstatic.com/store_item_assets/"
            "steam/apps/5678/header.jpg",
        )

        self.client.force_login(self.player_user)
        response = self.client.get(reverse("player_games"))
        self.assertContains(response, imported_cover)
        self.assertContains(response, "Test Game cover artwork")

    def test_staff_can_save_a_versioned_concept_project(self):
        self.client.force_login(self.admin_user)
        response = self.client.post(
            reverse("concept_positioning"),
            {
                "name": "Accessible RPG",
                "genres": "RPG",
                "categories": "Single-player",
                "price": "19.99",
                "platform": "windows",
                "notes": "Test the concept against public comparables.",
                "action": "save",
            },
        )
        self.assertEqual(response.status_code, 200)
        project = ConceptProject.objects.get(name="Accessible RPG")
        self.assertEqual(project.owner, self.admin_user)
        self.assertEqual(project.target_genres, ["RPG"])
        self.assertTrue(
            AnalysisRun.objects.filter(
                created_by=self.admin_user,
                method_name="transparent_similarity_baseline",
                method_version="v3",
            ).exists()
        )
        self.assertContains(response, "Saved:")

    def test_competitor_comparison_is_staff_only_and_uses_consistent_fields(self):
        second_game = Game.objects.create(
            title="Strategy Test",
            developer="Example Studio",
            genres=["Strategy"],
            average_rating=Decimal("77.00"),
        )
        anonymous_response = self.client.get(reverse("market_compare"))
        self.assertEqual(anonymous_response.status_code, 302)
        self.client.force_login(self.admin_user)
        response = self.client.get(
            reverse("market_compare"),
            {"game": [str(self.game.id), str(second_game.id)]},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Test Game")
        self.assertContains(response, "Strategy Test")
        self.assertContains(response, "Steam positive")
        self.assertContains(response, "Steam review sample")
        self.assertNotContains(response, "not verified sales")

    def test_data_quality_page_is_staff_only_and_labels_operational_checks(self):
        self.client.force_login(self.player_user)
        denied_response = self.client.get(reverse("evidence_quality"))
        self.assertEqual(denied_response.status_code, 302)
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("evidence_quality"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Games without genres")
        self.assertNotContains(response, "do not measure recommendation accuracy")

    def test_model_evaluation_explains_metrics_and_uses_latest_method_runs(self):
        common = {
            "task_type": "recommendation_evaluation",
            "method_version": "v1",
            "data_version": "test-snapshot",
            "sample_size": 100,
            "reference_date": timezone.now().date(),
        }
        for method, hit_rate, coverage in [
            ("global_popularity", 0.12, 0.02),
            ("genre_overlap", 0.09, 0.16),
            ("content_v2", 0.10, 0.18),
        ]:
            AnalysisRun.objects.create(
                method_name=method,
                metrics={
                    "hit_rate_at_10": hit_rate,
                    "ndcg_at_10": hit_rate / 2,
                    "mrr": hit_rate / 3,
                    "catalogue_coverage_at_max_k": coverage,
                },
                **common,
            )
        # An older duplicate must not create a second method card.
        older_run = AnalysisRun.objects.create(
            method_name="global_popularity",
            metrics={"hit_rate_at_10": 0.01},
            **common,
        )
        AnalysisRun.objects.filter(id=older_run.id).update(
            created_at=timezone.now() - timedelta(days=30)
        )
        AnalysisRun.objects.create(
            task_type="player_clustering",
            method_name="kmeans",
            method_version="v1",
            data_version="test-snapshot",
            feature_names=[
                "log_total_playtime",
                "log_review_count",
                "positive_rate",
                "genre_diversity",
                "days_since_last_active",
            ],
            sample_size=100,
            reference_date=timezone.now().date(),
            metrics={
                "selected_k": 3,
                "silhouette_score": 0.42,
                "stability_ari_mean": 0.98,
                "smallest_cluster_share": 0.01,
            },
            parameters={
                "cluster_sizes": {"0": 80, "1": 19, "2": 1},
                "cluster_centres": [
                    [9.7, 3.0, 0.50, 3.0, 12],
                    [8.6, 2.5, 0.84, 2.0, 30],
                    [10.1, 1.5, 0.45, 1.0, 2],
                ],
            },
        )

        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("admin_model_evaluation"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["recent_ml_runs"]), 4)
        self.assertEqual(len(response.context["recommendation_comparison"]), 3)
        self.assertEqual(
            response.context["recommendation_summary"]["best_label"],
            "Global popularity",
        )
        self.assertEqual(response.context["recommendation_summary"]["best_hit_count"], 12)
        self.assertEqual(
            response.context["recommendation_summary"]["diversity_label"],
            "Content V2",
        )
        self.assertEqual(
            response.context["commercial_summary"]["operating_model"],
            "Popularity-led discovery",
        )
        self.assertEqual(response.context["clustering_summary"]["smallest_cluster_size"], 1)
        cluster_labels = {
            profile["label"]
            for profile in response.context["clustering_summary"]["profiles"]
        }
        self.assertEqual(len(cluster_labels), 3)
        self.assertIn("Engaged critics", cluster_labels)
        self.assertIn("Satisfied casuals", cluster_labels)
        self.assertNotContains(response, "Evidence boundary")
        self.assertContains(response, "Recommendation channel comparison")
        self.assertContains(response, "Past choice recovered")
        self.assertContains(response, "Catalogue reach")
        self.assertContains(response, "Popular games")
        self.assertContains(response, "Genre match")
        self.assertNotContains(response, "Next experiment")
        self.assertNotContains(response, "Current research result")
        self.assertNotContains(response, "Research Result Visualisation")
        self.assertContains(response, "Turn discovery signals into action")
        self.assertContains(response, "Genre demand and market position")
        self.assertContains(response, "Games to watch")
        self.assertContains(response, "Games with the most positive system-cohort reviews")

    def test_model_evaluation_shows_multi_run_stability_results(self):
        """Render seed and scale sensitivity separately from the latest single run."""
        AnalysisRun.objects.create(
            task_type="stability_evaluation",
            method_name="multi_seed_scale_validation",
            method_version="v1",
            data_version="demo-stability-test",
            sample_size=100,
            reference_date=timezone.localdate(),
            parameters={"seeds": [11, 22], "player_sizes": [10, 20]},
            metrics={
                "top_k": 10,
                "scenario_count": 4,
                "seed_count": 2,
                "scale_count": 2,
                "overall": {
                    "content_v2_win_count": 3,
                    "content_v2_difference_vs_global": {
                        "mean": 0.025,
                        "stddev": 0.01,
                    },
                    "k_distribution": {"2": 3, "3": 1},
                },
                "by_size": {
                    "10": {
                        "scenario_count": 2,
                        "eligible_players": {"mean": 9},
                        "content_v2_win_count": 2,
                        "content_v2_difference_vs_global": {
                            "mean": 0.03,
                            "stddev": 0.01,
                        },
                        "k_distribution": {"2": 2},
                        "silhouette": {"mean": 0.42},
                        "stability_ari": {"mean": 0.95},
                        "methods": {
                            "global_popularity": {
                                "hit_rate": {"mean": 0.1, "stddev": 0.01},
                                "ndcg": {"mean": 0.05},
                                "mrr": {"mean": 0.04},
                                "coverage": {"mean": 0.2},
                            },
                            "content_v2": {
                                "hit_rate": {"mean": 0.13, "stddev": 0.02},
                                "ndcg": {"mean": 0.07},
                                "mrr": {"mean": 0.06},
                                "coverage": {"mean": 0.5},
                            },
                        },
                    }
                },
                "scenarios": [],
            },
        )
        self.client.force_login(self.admin_user)

        response = self.client.get(reverse("admin_model_evaluation"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Multi-run Stability")
        self.assertNotContains(response, "generated players")
        self.assertContains(response, "Games most often surfaced by content matching")
        self.assertNotContains(response, "Model validation details")
        self.assertContains(response, "Recommendation response")
        self.assertNotContains(
            response,
            "The result is suitable for a reproducible dissertation experiment",
        )
        self.assertNotContains(response, "Player Segmentation")
        self.assertNotContains(response, "Churn Risk Distribution")
        self.assertNotContains(response, "Genre Preference Distribution")
        self.assertNotContains(response, "Engagement Trend")


class ImportSteam2025CommandTests(TestCase):
    """Verify that the archive refreshes catalogue metadata and no player history."""

    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_directory.cleanup)

    def build_dataset_zip(self, *, omitted_member=None):
        """Build a minimal Steam-shaped archive for deterministic command tests."""
        members = {
            "Steam Game Dataseet 2025/genres.csv": "id,name\n1,RPG\n",
            "Steam Game Dataseet 2025/categories.csv": "id,name\n10,Single-player\n",
            "Steam Game Dataseet 2025/application_genres.csv": (
                "appid,genre_id\n100,1\n200,1\n"
            ),
            "Steam Game Dataseet 2025/application_categories.csv": (
                "appid,category_id\n100,10\n200,10\n"
            ),
            "Steam Game Dataseet 2025/applications.csv": (
                "appid,name,type,developer,header_image,release_date,is_free,"
                "mat_supports_windows,mat_supports_mac,mat_supports_linux,"
                "mat_final_price,metacritic_score,recommendations_total\n"
                "100,Imported RPG,game,Test Studio,https://example.test/100.jpg,"
                "2025-01-01,false,true,false,false,1999,80,5000\n"
                "200,Candidate RPG,game,Other Studio,https://example.test/200.jpg,"
                "2025-02-01,false,true,true,false,2499,75,3000\n"
            ),
        }
        if omitted_member:
            members.pop(omitted_member)

        archive_path = Path(self.temp_directory.name) / "steam-test.zip"
        with zipfile.ZipFile(archive_path, "w") as archive:
            for member_name, content in members.items():
                archive.writestr(member_name, content)
        return archive_path

    def run_import(self, archive_path):
        """Run the catalogue-only command and suppress routine console output."""
        call_command(
            "import_steam_2025",
            dataset_zip=str(archive_path),
            max_games=10,
            stdout=StringIO(),
        )

    def test_successful_import_records_checksum_parameters_and_counts(self):
        archive_path = self.build_dataset_zip()

        self.run_import(archive_path)

        import_run = ImportRun.objects.get()
        self.assertEqual(import_run.status, "succeeded")
        self.assertEqual(len(import_run.source_checksum), 64)
        self.assertEqual(import_run.parameters["scope"], "catalogue_metadata_only")
        self.assertFalse(import_run.parameters["player_reviews_imported"])
        self.assertEqual(import_run.rows_read, 2)
        self.assertEqual(import_run.rows_accepted, 2)
        self.assertEqual(import_run.rows_skipped, 0)
        self.assertEqual(import_run.rows_failed, 0)
        self.assertEqual(import_run.quality_summary["player_review_rows_imported"], 0)
        self.assertIsNotNone(import_run.completed_at)
        self.assertEqual(Game.objects.get(steam_app_id=100).developer, "Test Studio")
        self.assertEqual(Game.objects.get(steam_app_id=100).genres, ["RPG"])
        self.assertEqual(PlayerProfile.objects.count(), 0)
        self.assertEqual(PlayerGameInteraction.objects.count(), 0)

    def test_catalogue_import_preserves_live_steam_and_local_user_evidence(self):
        """Refreshing catalogue fields must not touch API caches or system users."""
        retained_game = Game.objects.create(steam_app_id=999, title="Retained live game")
        SteamReviewSummary.objects.create(
            game=retained_game,
            total_positive=9,
            total_negative=1,
            total_reviews=10,
            positive_percentage=Decimal("90.00"),
            source_url="https://store.steampowered.com/appreviews/999?json=1",
        )
        local_user = User.objects.create_user(username="retained-local")
        PlayerProfile.objects.create(
            user=local_user,
            data_source=PlayerProfile.DataSource.LOCAL,
            display_name="Retained Local",
        )
        GameReview.objects.create(
            user=local_user,
            game=retained_game,
            rating=5,
            comment="Keep this local review.",
        )
        self.run_import(self.build_dataset_zip())

        self.assertTrue(Game.objects.filter(pk=retained_game.pk).exists())
        self.assertTrue(SteamReviewSummary.objects.filter(game=retained_game).exists())
        self.assertTrue(PlayerProfile.objects.filter(user=local_user).exists())
        self.assertTrue(GameReview.objects.filter(user=local_user, game=retained_game).exists())

    def test_max_games_limits_catalogue_by_source_popularity(self):
        archive_path = self.build_dataset_zip()
        call_command(
            "import_steam_2025",
            dataset_zip=str(archive_path),
            max_games=1,
            stdout=StringIO(),
        )

        self.assertEqual(Game.objects.count(), 1)
        self.assertTrue(Game.objects.filter(steam_app_id=100).exists())
        self.assertEqual(ImportRun.objects.get().rows_skipped, 1)

    def test_failed_validation_closes_import_run_with_error_evidence(self):
        # A missing source table should fail without losing the run record.
        missing_member = "Steam Game Dataseet 2025/categories.csv"
        archive_path = self.build_dataset_zip(omitted_member=missing_member)

        with self.assertRaises(CommandError):
            self.run_import(archive_path)

        import_run = ImportRun.objects.get()
        self.assertEqual(import_run.status, "failed")
        self.assertEqual(len(import_run.source_checksum), 64)
        self.assertIn("missing", import_run.quality_summary["error"].lower())
        self.assertIsNotNone(import_run.completed_at)


class ModelServingPolicyTests(TestCase):
    """Ensure offline experiments cannot silently become the visible model."""

    def test_demo_candidate_remains_behind_the_fallback(self):
        AnalysisRun.objects.create(
            task_type="recommendation_evaluation",
            method_name="content_v2",
            data_version="demo-seed-42",
            metrics={
                "deployment_gates": [
                    {"name": name, "passed": True}
                    for name in (
                        "beats_global_popularity",
                        "paired_ci_above_zero",
                        "coverage_guardrail",
                        "temporal_guardrail",
                        "segment_guardrail",
                    )
                ]
            },
        )

        status = recommendation_serving_status()

        self.assertFalse(status["promoted"])
        self.assertEqual(status["serving_label"], "Catalogue recommendation mix")

    @override_settings(
        MODEL_MIN_OBSERVED_IMPRESSIONS=1,
        MODEL_MIN_OBSERVED_INTENT_EVENTS=1,
    )
    def test_observed_candidate_requires_and_accepts_visible_feedback(self):
        user = User.objects.create_user(username="policy-player")
        player = PlayerProfile.objects.create(
            user=user,
            data_source=PlayerProfile.DataSource.LOCAL,
            display_name="Policy Player",
        )
        game = Game.objects.create(title="Policy Game")
        AnalysisRun.objects.create(
            task_type="recommendation_evaluation",
            method_name="content_v2",
            data_version="observed-2026-08-25",
            metrics={
                "deployment_gates": [
                    {"name": name, "passed": True}
                    for name in (
                        "beats_global_popularity",
                        "paired_ci_above_zero",
                        "coverage_guardrail",
                        "temporal_guardrail",
                        "segment_guardrail",
                    )
                ]
            },
        )
        delivery = RecommendationDelivery.objects.create(
            player=player,
            game=game,
            model_name="content_v2",
            model_version="v2",
            rank_position=1,
            score=Decimal("1.0"),
        )
        for event_type in (
            RecommendationEvent.EventType.IMPRESSION,
            RecommendationEvent.EventType.DETAIL_VIEW,
        ):
            RecommendationEvent.objects.create(
                delivery=delivery,
                player=player,
                game=game,
                event_type=event_type,
                model_name="content_v2",
                model_version="v2",
                rank_position=1,
            )

        status = recommendation_serving_status()

        self.assertTrue(status["promoted"])
        self.assertEqual(status["serving_label"], "Content V2")


class MachineLearningExperimentTests(TestCase):
    """Cover temporal splits, ranking metrics, clustering, and command persistence."""

    def test_audience_labels_cover_all_engagement_satisfaction_quadrants(self):
        profiles = [
            {"size": 25, "share": 25, "total_hours": 300, "positive_rate": 90, "genre_diversity": 4},
            {"size": 25, "share": 25, "total_hours": 300, "positive_rate": 40, "genre_diversity": 4},
            {"size": 25, "share": 25, "total_hours": 20, "positive_rate": 90, "genre_diversity": 4},
            {"size": 25, "share": 25, "total_hours": 20, "positive_rate": 40, "genre_diversity": 4},
        ]

        labels = {row["label"] for row in assign_cluster_profile_labels(profiles)}

        self.assertEqual(
            labels,
            {
                "Loyal enthusiasts",
                "Engaged critics",
                "Satisfied casuals",
                "Low-engagement critics",
            },
        )

    def test_business_matrix_keeps_all_four_quadrants(self):
        inputs = [
            ("loyal", 1200, True),
            ("engaged-critic", 1200, False),
            ("satisfied-casual", 60, True),
            ("low-engagement-critic", 60, False),
        ]
        for index, (name, playtime, positive) in enumerate(inputs):
            user = User.objects.create_user(username=f"matrix-{name}")
            profile = PlayerProfile.objects.create(
                user=user,
                data_source=PlayerProfile.DataSource.LOCAL,
                display_name=name,
            )
            PlayerGameInteraction.objects.create(
                player=profile,
                game=self.games[index],
                event_type=PlayerGameInteraction.EventType.REVIEW,
                external_review_id=f"matrix-{index}",
                playtime_minutes=playtime,
                is_recommended=positive,
                occurred_at=self.base_time,
            )

        matrix = engagement_satisfaction_context(
            PlayerProfile.DataSource.LOCAL
        )

        self.assertEqual(matrix["player_count"], 4)
        self.assertTrue(all(row["size"] == 1 for row in matrix["quadrants"]))

    def setUp(self):
        """Create a compact catalogue and player sample for ML experiments."""
        self.base_time = datetime(2022, 1, 1, tzinfo=dt_timezone.utc)
        self.games = [
            Game.objects.create(
                title=f"ML Game {index}",
                genres=[genre],
                average_rating=Decimal(str(rating)),
                recommendations_total=popularity,
            )
            for index, (genre, rating, popularity) in enumerate(
                [
                    ("RPG", 80, 500),
                    ("RPG", 90, 1000),
                    ("Strategy", 75, 300),
                    ("Action", 70, 200),
                ],
                start=1,
            )
        ]
        self.players = []
        for index in range(3):
            user = User.objects.create_user(username=f"ml-player-{index}")
            self.players.append(
                PlayerProfile.objects.create(
                    user=user,
                    data_source=PlayerProfile.DataSource.SYNTHETIC_LOCAL,
                    display_name=f"ML Player {index}",
                    total_playtime_minutes=600 * (index + 1),
                    recent_playtime_minutes=30 * index,
                    review_count=3,
                    positive_rate=Decimal("66.67"),
                    genre_diversity=index + 1,
                    last_active_at=self.base_time + timedelta(days=index + 3),
                )
            )

        # The first player has two training events followed by an unseen positive target.
        for offset, (game, positive) in enumerate(
            [(self.games[0], True), (self.games[2], False), (self.games[1], True)]
        ):
            PlayerGameInteraction.objects.create(
                player=self.players[0],
                game=game,
                event_type=PlayerGameInteraction.EventType.REVIEW,
                external_review_id=f"demo-ml-review-{offset}",
                is_recommended=positive,
                occurred_at=self.base_time + timedelta(days=offset),
            )
        for index, player in enumerate(self.players[1:], start=1):
            PlayerGameInteraction.objects.create(
                player=player,
                game=self.games[index + 1],
                event_type=PlayerGameInteraction.EventType.REVIEW,
                external_review_id=f"demo-ml-profile-review-{index}",
                playtime_minutes=120 * index,
                is_recommended=bool(index % 2),
                occurred_at=self.base_time + timedelta(days=index),
            )

    def interaction_records(self):
        """Return immutable records matching the database interactions."""
        return [
            InteractionRecord(
                player_id=row.player_id,
                game_id=row.game_id,
                occurred_at=row.occurred_at,
                is_positive=row.is_recommended is True,
            )
            for row in PlayerGameInteraction.objects.order_by("occurred_at", "id")
        ]

    def game_features(self):
        """Return catalogue features keyed by database game ID."""
        return {
            game.id: GameFeatures(
                game_id=game.id,
                genres=frozenset(game.genres),
                rating=float(game.average_rating),
                recommendations_total=game.recommendations_total,
            )
            for game in self.games
        }

    def test_leave_last_positive_split_uses_only_earlier_unseen_history(self):
        records = self.interaction_records()

        cases = build_leave_last_positive_cases(records, min_history=2)

        self.assertEqual(len(cases), 1)
        case = cases[0]
        self.assertEqual(case.target_game_id, self.games[1].id)
        self.assertTrue(all(row.occurred_at < case.target_at for row in case.training))
        self.assertNotIn(case.target_game_id, {row.game_id for row in case.training})

    def test_popularity_ranking_ignores_events_after_the_target(self):
        records = self.interaction_records()
        case = build_leave_last_positive_cases(records, min_history=2)[0]
        future_event = InteractionRecord(
            player_id=999,
            game_id=self.games[3].id,
            occurred_at=case.target_at + timedelta(days=30),
            is_positive=True,
        )

        ranking = rank_recommendations(
            "global_popularity",
            case,
            self.game_features(),
            records + [future_event] * 20,
        )

        self.assertGreater(ranking.index(self.games[1].id), -1)
        self.assertGreater(ranking.index(self.games[3].id), 0)

    def test_recommendation_metrics_use_the_same_eligible_cases(self):
        records = self.interaction_records()
        cases = build_leave_last_positive_cases(records, min_history=2)

        metrics = evaluate_recommendation_method(
            "content_v2",
            cases,
            self.game_features(),
            records,
            [1, 3],
        )

        self.assertEqual(metrics["eligible_players"], 1)
        self.assertGreaterEqual(metrics["hit_rate_at_3"], metrics["hit_rate_at_1"])
        self.assertGreaterEqual(metrics["ndcg_at_3"], metrics["ndcg_at_1"])

    def test_content_v2_uses_compatible_content_candidates(self):
        records = self.interaction_records()
        case = build_leave_last_positive_cases(records, min_history=2)[0]

        ranking = rank_recommendations(
            "content_v2",
            case,
            self.game_features(),
            records,
        )

        self.assertIn(self.games[1].id, ranking)
        self.assertNotIn(self.games[3].id, ranking)

    def test_paired_bootstrap_reports_candidate_difference(self):
        baseline = [
            {"player_id": 1, "hits": {"10": 0}},
            {"player_id": 2, "hits": {"10": 0}},
        ]
        candidate = [
            {"player_id": 1, "hits": {"10": 1}},
            {"player_id": 2, "hits": {"10": 1}},
        ]

        result = paired_bootstrap_difference(
            baseline,
            candidate,
            10,
            resamples=100,
            random_seed=7,
        )

        self.assertEqual(result["difference"], 1.0)
        self.assertGreater(result["ci_low"], 0)

    def test_kmeans_selection_is_reproducible(self):
        feature_rows = [
            (1, 1, 1, 1, 0.9, 1, 2),
            (2, 1.1, 1, 1.2, 0.8, 1, 3),
            (3, 8, 7, 6, 0.4, 6, 200),
            (4, 8.2, 7.1, 6.2, 0.5, 5, 190),
        ]

        first = fit_kmeans_profiles(feature_rows, min_k=2, max_k=2, random_seed=7)
        second = fit_kmeans_profiles(feature_rows, min_k=2, max_k=2, random_seed=7)

        self.assertEqual(first["selected_k"], 2)
        self.assertEqual(first["assignments"], second["assignments"])
        self.assertGreater(first["silhouette_score"], 0)
        self.assertEqual(first["stability_ari_mean"], second["stability_ari_mean"])
        self.assertGreaterEqual(first["stability_ari_mean"], 0)
        self.assertEqual(first["smallest_cluster_size"], 2)

    def test_kmeans_rejects_samples_that_cannot_form_valid_clusters(self):
        with self.assertRaisesMessage(ValueError, "At least three player profiles"):
            fit_kmeans_profiles(
                [(1, 1, 1, 1, 0.8, 1, 2), (2, 2, 2, 2, 0.7, 2, 3)],
                min_k=2,
                max_k=2,
                random_seed=7,
            )

    def test_management_command_persists_research_and_readiness_runs(self):
        output = StringIO()
        local_user = User.objects.create_user(username="local-cluster-exclusion")
        local_profile = PlayerProfile.objects.create(
            user=local_user,
            display_name="Local Cluster Exclusion",
            total_playtime_minutes=999999,
            review_count=999,
            positive_rate=Decimal("100.00"),
            genre_diversity=99,
            last_active_at=timezone.now(),
        )
        PlayerGameInteraction.objects.create(
            player=local_profile,
            game=self.games[3],
            event_type=PlayerGameInteraction.EventType.REVIEW,
            is_recommended=True,
            occurred_at=timezone.now(),
        )

        call_command(
            "run_ml_experiments",
            data_mode="demo",
            top_k=[1, 3],
            min_history=2,
            cluster_min_k=2,
            cluster_max_k=2,
            random_seed=7,
            bootstrap_resamples=100,
            stdout=output,
        )

        self.assertEqual(
            AnalysisRun.objects.filter(task_type="recommendation_evaluation").count(),
            3,
        )
        cluster_run = AnalysisRun.objects.get(task_type="player_clustering")
        self.assertEqual(cluster_run.method_name, "kmeans")
        self.assertEqual(cluster_run.parameters["random_seed"], 7)
        self.assertEqual(cluster_run.sample_size, 3)
        self.assertTrue(
            all(
                run.sample_size == 1
                for run in AnalysisRun.objects.filter(task_type="recommendation_evaluation")
            )
        )
        candidate_run = AnalysisRun.objects.get(
            task_type="recommendation_evaluation",
            method_name="content_v2",
        )
        self.assertIn("hit_rate_at_3", candidate_run.metrics)
        self.assertTrue(AnalysisRun.objects.filter(task_type="feedback_readiness").exists())
        self.assertIn("decision_summary", candidate_run.metrics)
