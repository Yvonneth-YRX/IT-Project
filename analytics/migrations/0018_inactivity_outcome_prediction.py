# Generated manually to keep the analytical outcome and prediction schema explicit.

from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [("analytics", "0017_remove_historical_player_data")]

    operations = [
        migrations.CreateModel(
            name="InactivityOutcome",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("snapshot_at", models.DateTimeField()),
                ("horizon_days", models.PositiveSmallIntegerField(default=30)),
                ("is_inactive", models.BooleanField()),
                ("is_synthetic", models.BooleanField(default=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("player", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="inactivity_outcomes", to="analytics.playerprofile")),
            ],
            options={"indexes": [models.Index(fields=["snapshot_at", "horizon_days"], name="inactive_outcome_window_idx")]},
        ),
        migrations.CreateModel(
            name="InactivityPrediction",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("probability", models.DecimalField(decimal_places=4, max_digits=5)),
                ("risk_level", models.CharField(max_length=16)),
                ("explanation", models.JSONField(blank=True, default=list)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("analysis_run", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="inactivity_predictions", to="analytics.analysisrun")),
                ("outcome", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="predictions", to="analytics.inactivityoutcome")),
                ("player", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="inactivity_predictions", to="analytics.playerprofile")),
            ],
            options={"ordering": ["-probability", "player__display_name"], "indexes": [models.Index(fields=["analysis_run", "risk_level"], name="inactive_prediction_run_idx")]},
        ),
        migrations.AddConstraint(model_name="inactivityoutcome", constraint=models.UniqueConstraint(fields=("player", "snapshot_at", "horizon_days"), name="unique_inactivity_outcome_window")),
    ]
