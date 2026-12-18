from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("orders", "0030_operations_review")]
    operations = [
        migrations.AddField(model_name="food", name="archived",
                            field=models.BooleanField(default=False, editable=False)),
        migrations.AddConstraint(model_name="food", constraint=models.CheckConstraint(
            condition=models.Q(archived=False) | models.Q(available=False),
            name="archived_food_unavailable")),
    ]
