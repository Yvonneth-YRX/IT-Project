from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone


class Migration(migrations.Migration):
    dependencies = [("analytics", "0005_conceptproject_importrun_analysisrun")]

    operations = [
        migrations.CreateModel(
            name="RecommendationDelivery",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("model_name", models.CharField(max_length=120)),
                ("model_version", models.CharField(default="v1", max_length=40)),
                ("rank_position", models.PositiveIntegerField()),
                ("score", models.DecimalField(decimal_places=4, max_digits=10)),
                ("reason", models.TextField(blank=True)),
                ("is_shadow", models.BooleanField(default=False)),
                ("served_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("analysis_run", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="recommendation_deliveries", to="analytics.analysisrun")),
                ("game", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="recommendation_deliveries", to="analytics.game")),
                ("player", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="recommendation_deliveries", to="analytics.playerprofile")),
            ],
            options={"ordering": ["-served_at", "rank_position"]},
        ),
        migrations.CreateModel(
            name="RecommendationEvent",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("event_type", models.CharField(choices=[("impression", "Impression"), ("click", "Click"), ("detail_view", "Detail view"), ("favourite", "Favourite"), ("dismiss", "Not interested")], max_length=24)),
                ("model_name", models.CharField(max_length=120)),
                ("model_version", models.CharField(max_length=40)),
                ("rank_position", models.PositiveIntegerField()),
                ("context", models.JSONField(blank=True, default=dict)),
                ("occurred_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("delivery", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="events", to="analytics.recommendationdelivery")),
                ("game", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="recommendation_events", to="analytics.game")),
                ("player", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="recommendation_events", to="analytics.playerprofile")),
            ],
            options={"ordering": ["-occurred_at"]},
        ),
        migrations.CreateModel(
            name="ResearchConclusion",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("research_question", models.TextField()),
                ("status", models.CharField(choices=[("not_ready", "Not ready"), ("experimental", "Experimental"), ("shadow_ready", "Ready for shadow mode"), ("deployment_ready", "Ready for controlled deployment")], max_length=32)),
                ("decision", models.TextField()),
                ("primary_finding", models.TextField()),
                ("evidence", models.JSONField(blank=True, default=dict)),
                ("possible_explanations", models.JSONField(blank=True, default=list)),
                ("limitations", models.JSONField(blank=True, default=list)),
                ("recommended_actions", models.JSONField(blank=True, default=list)),
                ("deployment_gates", models.JSONField(blank=True, default=list)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("analysis_run", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name="research_conclusion", to="analytics.analysisrun")),
            ],
        ),
        migrations.AddIndex(model_name="recommendationdelivery", index=models.Index(fields=["player", "served_at"], name="rec_del_player_time_idx")),
        migrations.AddIndex(model_name="recommendationdelivery", index=models.Index(fields=["model_name", "model_version", "is_shadow"], name="rec_del_model_mode_idx")),
        migrations.AddIndex(model_name="recommendationevent", index=models.Index(fields=["event_type", "occurred_at"], name="rec_evt_type_time_idx")),
        migrations.AddIndex(model_name="recommendationevent", index=models.Index(fields=["player", "model_version", "occurred_at"], name="rec_evt_player_model_idx")),
    ]
