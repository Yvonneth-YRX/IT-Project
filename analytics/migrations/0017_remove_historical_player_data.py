from django.db import migrations, models


def remove_historical_player_data(apps, schema_editor):
    """Delete obsolete imported player accounts and all cascading behaviour."""
    PlayerProfile = apps.get_model("analytics", "PlayerProfile")
    User = apps.get_model("auth", "User")
    user_ids = list(
        PlayerProfile.objects.filter(data_source="historical_steam").values_list(
            "user_id", flat=True
        )
    )
    if user_ids:
        User.objects.filter(id__in=user_ids).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("analytics", "0016_playerprofile_onboarding_preferences"),
    ]

    operations = [
        migrations.RunPython(remove_historical_player_data, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="playerprofile",
            name="data_source",
            field=models.CharField(
                choices=[
                    ("local", "Local account"),
                    ("synthetic_local", "Synthetic local test account"),
                    ("steam_connected", "Steam-connected account"),
                ],
                default="local",
                max_length=24,
            ),
        ),
    ]
