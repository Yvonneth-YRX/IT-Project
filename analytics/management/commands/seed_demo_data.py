import random
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand
from django.utils import timezone

from analytics.models import (
    ChurnPrediction,
    Game,
    GameTrendSnapshot,
    ModelEvaluationResult,
    PlayerGameInteraction,
    PlayerProfile,
    PlayerSegment,
    RecommendationResult,
)


class Command(BaseCommand):
    help = "Create demo users and sample player analytics data."

    def handle(self, *args, **options):
        random.seed(42)
        now = timezone.now()

        admin_user = self.create_user("admin_demo", "admin@example.com", is_staff=True, is_superuser=True)
        self.create_user("player_demo", "player@example.com")

        games = self.create_games()
        players = self.create_players()

        for player in players:
            self.create_interactions(player, games, now)
            self.create_recommendations(player, games)
            self.create_churn_prediction(player)
            self.create_segment(player)

        self.create_trend_snapshots(games, now)
        self.create_model_evaluations()

        self.stdout.write(self.style.SUCCESS("Demo data created."))
        self.stdout.write("Player login: player_demo / demo12345")
        self.stdout.write("Admin login: admin_demo / demo12345")
        self.stdout.write(f"Admin user id: {admin_user.id}")

    def create_user(self, username, email, is_staff=False, is_superuser=False):
        user, created = User.objects.get_or_create(
            username=username,
            defaults={
                "email": email,
                "is_staff": is_staff,
                "is_superuser": is_superuser,
            },
        )
        if created:
            user.set_password("demo12345")
        user.email = email
        user.is_staff = is_staff
        user.is_superuser = is_superuser
        user.save()
        return user

    def create_players(self):
        player_specs = [
            ("player_demo", "Demo Player", PlayerProfile.Segment.EXPLORER, ["RPG", "Strategy", "Adventure"]),
            ("alex", "Alex", PlayerProfile.Segment.CASUAL, ["Puzzle", "Adventure"]),
            ("sam", "Sam", PlayerProfile.Segment.HARDCORE, ["RPG", "Action"]),
            ("mia", "Mia", PlayerProfile.Segment.COMPETITIVE, ["FPS", "Strategy"]),
            ("lee", "Lee", PlayerProfile.Segment.SOCIAL, ["Co-op", "Simulation"]),
        ]
        players = []
        for username, display_name, segment, genres in player_specs:
            user = self.create_user(username, f"{username}@example.com")
            player, _ = PlayerProfile.objects.update_or_create(
                user=user,
                defaults={
                    "display_name": display_name,
                    "segment": segment,
                    "preferred_genres": genres,
                    "last_active_at": timezone.now() - timedelta(days=random.randint(1, 20)),
                    "total_playtime_minutes": random.randint(600, 9000),
                },
            )
            players.append(player)
        return players

    def create_games(self):
        game_specs = [
            ("Stellar Frontier", ["Strategy", "Simulation"], "Northstar Studio", Decimal("19.99")),
            ("Dungeon Bloom", ["RPG", "Adventure"], "Lantern Works", Decimal("24.99")),
            ("Arena Pulse", ["FPS", "Competitive"], "Pulse Interactive", Decimal("0.00")),
            ("Quiet Islands", ["Puzzle", "Casual"], "Harbour Games", Decimal("9.99")),
            ("Mecha Tactics", ["Strategy", "Action"], "Gridline Labs", Decimal("29.99")),
            ("Cozy Colony", ["Simulation", "Co-op"], "Soft Sun", Decimal("14.99")),
            ("Ancient Roads", ["Adventure", "RPG"], "Stone Path", Decimal("17.99")),
            ("Rocket Circuit", ["Racing", "Competitive"], "Vector Bay", Decimal("12.99")),
        ]
        games = []
        for index, (title, genres, developer, price) in enumerate(game_specs, start=1001):
            game, _ = Game.objects.update_or_create(
                steam_app_id=index,
                defaults={
                    "title": title,
                    "genres": genres,
                    "developer": developer,
                    "price": price,
                    "average_rating": Decimal(str(random.randint(72, 95))),
                    "popularity_score": Decimal(str(random.randint(40, 98))),
                },
            )
            games.append(game)
        return games

    def create_interactions(self, player, games, now):
        PlayerGameInteraction.objects.filter(player=player).delete()
        for days_ago in range(1, 31):
            for game in random.sample(games, k=random.randint(1, 3)):
                PlayerGameInteraction.objects.create(
                    player=player,
                    game=game,
                    event_type=PlayerGameInteraction.EventType.PLAY_SESSION,
                    playtime_minutes=random.randint(15, 180),
                    rating=Decimal(str(random.randint(6, 10))),
                    is_recommended=random.choice([True, True, True, False]),
                    occurred_at=now - timedelta(days=days_ago, hours=random.randint(0, 23)),
                )

    def create_recommendations(self, player, games):
        RecommendationResult.objects.filter(player=player).delete()
        preferred = set(player.preferred_genres)
        for game in games:
            overlap = preferred.intersection(set(game.genres))
            if not overlap and random.random() < 0.45:
                continue
            score = Decimal(str(min(99, 62 + len(overlap) * 12 + random.randint(0, 15))))
            reason = (
                f"Recommended because it matches your interest in {', '.join(overlap) or 'similar player behaviour'} "
                "and has strong platform engagement."
            )
            RecommendationResult.objects.create(
                player=player,
                game=game,
                match_score=score,
                reason=reason,
            )

    def create_churn_prediction(self, player):
        ChurnPrediction.objects.filter(player=player).delete()
        risk_score = Decimal(str(random.randint(8, 92)))
        if risk_score >= 70:
            risk_level = ChurnPrediction.RiskLevel.HIGH
        elif risk_score >= 40:
            risk_level = ChurnPrediction.RiskLevel.MEDIUM
        else:
            risk_level = ChurnPrediction.RiskLevel.LOW

        ChurnPrediction.objects.create(
            player=player,
            risk_level=risk_level,
            risk_score=risk_score,
            explanation=[
                "Recent activity level",
                "Playtime trend",
                "Recommendation engagement",
            ],
        )

    def create_segment(self, player):
        PlayerSegment.objects.filter(player=player).delete()
        PlayerSegment.objects.create(
            player=player,
            label=player.get_segment_display(),
            confidence=Decimal(str(random.randint(70, 96))),
            features_summary={
                "preferred_genres": player.preferred_genres,
                "total_playtime_minutes": player.total_playtime_minutes,
            },
        )

    def create_trend_snapshots(self, games, now):
        GameTrendSnapshot.objects.all().delete()
        for game in games:
            for days_ago in range(0, 30):
                for genre in game.genres[:2]:
                    sessions = random.randint(20, 220)
                    unique_players = random.randint(10, sessions)
                    GameTrendSnapshot.objects.create(
                        game=game,
                        date=(now - timedelta(days=days_ago)).date(),
                        genre=genre,
                        unique_players=unique_players,
                        play_sessions=sessions,
                        total_playtime_minutes=sessions * random.randint(20, 95),
                        average_rating=game.average_rating,
                        popularity_score=Decimal(str(random.randint(30, 100))),
                    )

    def create_model_evaluations(self):
        ModelEvaluationResult.objects.all().delete()
        metrics = [
            ("K-Means Segmentation", "silhouette_score", Decimal("0.6120")),
            ("Churn Random Forest", "accuracy", Decimal("0.8410")),
            ("Churn Random Forest", "precision", Decimal("0.8060")),
            ("Churn Random Forest", "recall", Decimal("0.7830")),
            ("Hybrid Recommendation", "precision_at_10", Decimal("0.3270")),
        ]
        for model_name, metric_name, metric_value in metrics:
            ModelEvaluationResult.objects.create(
                model_name=model_name,
                metric_name=metric_name,
                metric_value=metric_value,
                details={"source": "demo baseline"},
            )
