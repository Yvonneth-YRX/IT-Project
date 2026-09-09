from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("analytics", "0003_alter_modelevaluationresult_metric_value"),
    ]

    operations = [
        migrations.AddField(
            model_name="game",
            name="cover_image_url",
            field=models.URLField(blank=True, max_length=500),
        ),
    ]
