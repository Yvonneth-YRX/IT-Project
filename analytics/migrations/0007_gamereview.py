from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("analytics", "0006_recommendation_research_workflow"),
    ]

    operations = [
        migrations.CreateModel(
            name="GameReview",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("rating", models.PositiveSmallIntegerField(choices=[(1, "1 / 5"), (2, "2 / 5"), (3, "3 / 5"), (4, "4 / 5"), (5, "5 / 5")])),
                ("is_recommended", models.BooleanField(choices=[(True, "Recommended"), (False, "Not recommended")])),
                ("title", models.CharField(blank=True, max_length=120)),
                ("comment", models.TextField(max_length=2000)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("game", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="user_reviews", to="analytics.game")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="game_reviews", to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "ordering": ["-updated_at", "-id"],
                "indexes": [models.Index(fields=["game", "-updated_at"], name="review_game_time_idx")],
                "constraints": [models.UniqueConstraint(fields=("user", "game"), name="unique_user_review_per_game")],
            },
        ),
    ]
