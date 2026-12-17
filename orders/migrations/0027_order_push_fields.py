from django.db import migrations, models
import django.utils.timezone


class Migration(migrations.Migration):
    dependencies = [
        ("orders", "0026_food_image"),
    ]

    operations = [
        migrations.AddField(
            model_name="order",
            name="notified_statuses",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="order",
            name="status_updated_at",
            field=models.DateTimeField(default=django.utils.timezone.now),
        ),
    ]
