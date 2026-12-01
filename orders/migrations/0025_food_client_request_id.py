from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("orders", "0024_food_image_file"),
    ]

    operations = [
        migrations.AddField(
            model_name="food",
            name="client_request_id",
            field=models.CharField(blank=True, max_length=64, null=True),
        ),
        migrations.AddConstraint(
            model_name="food",
            constraint=models.UniqueConstraint(
                condition=models.Q(("client_request_id__isnull", False)),
                fields=("restaurant", "client_request_id"),
                name="unique_restaurant_food_client_request_id",
            ),
        ),
    ]
