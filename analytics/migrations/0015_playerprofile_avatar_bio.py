from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("analytics", "0014_remove_churnprediction_player_and_more")]

    operations = [
        migrations.AddField(
            model_name="playerprofile",
            name="avatar",
            field=models.ImageField(blank=True, upload_to="avatars/%Y/%m/"),
        ),
        migrations.AddField(
            model_name="playerprofile",
            name="bio",
            field=models.CharField(blank=True, max_length=240),
        ),
    ]
