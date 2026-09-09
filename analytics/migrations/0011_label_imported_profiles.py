from django.db import migrations
from django.db.models import Q


def label_imported_profiles(apps, schema_editor):
    """Label accounts created by the historical importer using its fixed names."""
    PlayerProfile = apps.get_model("analytics", "PlayerProfile")
    PlayerProfile.objects.filter(
        Q(user__username="player_demo") | Q(user__username__startswith="steam_"),
        steam_id__isnull=False,
    ).update(data_source="historical_steam")


class Migration(migrations.Migration):

    dependencies = [
        ("analytics", "0010_playerprofile_data_source"),
    ]

    operations = [
        migrations.RunPython(label_imported_profiles, migrations.RunPython.noop),
    ]
