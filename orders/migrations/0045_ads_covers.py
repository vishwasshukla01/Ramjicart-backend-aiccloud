from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("orders", "0044_partner_order_pricing")]
    operations = [
        migrations.AddField(
            model_name=model,
            name="ads_cover",
            field=models.FileField(blank=True, editable=False, upload_to="ads-covers/"),
        )
        for model in ("restaurant", "advertiser")
    ]
