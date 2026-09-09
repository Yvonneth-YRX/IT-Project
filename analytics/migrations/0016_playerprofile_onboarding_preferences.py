from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("analytics", "0015_playerprofile_avatar_bio"),
    ]

    operations = [
        migrations.AddField(
            model_name="playerprofile",
            name="declared_genres",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="playerprofile",
            name="onboarding_completed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
