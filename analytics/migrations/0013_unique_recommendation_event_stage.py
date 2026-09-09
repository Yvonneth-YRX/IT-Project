from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("analytics", "0012_gamereview_is_synthetic_and_more")]

    operations = [
        migrations.AddConstraint(
            model_name="recommendationevent",
            constraint=models.UniqueConstraint(
                condition=models.Q(("delivery__isnull", False)),
                fields=("delivery", "event_type"),
                name="unique_event_stage_per_delivery",
            ),
        ),
    ]
