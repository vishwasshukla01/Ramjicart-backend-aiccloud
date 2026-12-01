from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("orders", "0025_food_client_request_id"),
    ]

    operations = [
        migrations.CreateModel(
            name="FoodImage",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("image_file", models.ImageField(upload_to="food-images/")),
                ("position", models.PositiveSmallIntegerField(default=0)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("food", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="images", to="orders.food")),
            ],
            options={
                "ordering": ["position", "id"],
            },
        ),
    ]
