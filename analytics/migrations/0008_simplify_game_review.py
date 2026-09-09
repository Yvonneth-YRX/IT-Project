from django.db import migrations, models


def derive_recommendation_from_rating(apps, schema_editor):
    """Backfill the derived sentiment for reviews created before this migration."""
    GameReview = apps.get_model("analytics", "GameReview")
    GameReview.objects.filter(rating__lte=2).update(is_recommended=False)
    GameReview.objects.filter(rating=3).update(is_recommended=None)
    GameReview.objects.filter(rating__gte=4).update(is_recommended=True)


class Migration(migrations.Migration):
    dependencies = [("analytics", "0007_gamereview")]

    operations = [
        migrations.AlterField(
            model_name="gamereview",
            name="is_recommended",
            field=models.BooleanField(editable=False, null=True),
        ),
        migrations.RunPython(
            derive_recommendation_from_rating,
            migrations.RunPython.noop,
        ),
        migrations.RemoveField(
            model_name="gamereview",
            name="title",
        ),
    ]
