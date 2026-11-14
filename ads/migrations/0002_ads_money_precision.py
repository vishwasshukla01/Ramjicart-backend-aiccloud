import decimal

import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("ads", "0001_initial")]

    operations = [
        migrations.AlterField(
            model_name="ad",
            name="rate_per_view",
            field=models.DecimalField(decimal_places=4, default=decimal.Decimal("0"), max_digits=14, validators=[django.core.validators.MinValueValidator(decimal.Decimal("0"))]),
        ),
        migrations.AlterField(
            model_name="ad",
            name="rate_per_click",
            field=models.DecimalField(decimal_places=4, default=decimal.Decimal("0"), max_digits=14, validators=[django.core.validators.MinValueValidator(decimal.Decimal("0"))]),
        ),
        migrations.AlterField(
            model_name="ad",
            name="rate_per_like",
            field=models.DecimalField(decimal_places=4, default=decimal.Decimal("0"), max_digits=14, validators=[django.core.validators.MinValueValidator(decimal.Decimal("0"))]),
        ),
        migrations.AlterField(
            model_name="ad",
            name="total_budget",
            field=models.DecimalField(decimal_places=4, default=decimal.Decimal("0"), max_digits=14, validators=[django.core.validators.MinValueValidator(decimal.Decimal("0"))]),
        ),
        migrations.AlterField(
            model_name="ad",
            name="daily_budget_cap",
            field=models.DecimalField(blank=True, decimal_places=4, max_digits=14, null=True, validators=[django.core.validators.MinValueValidator(decimal.Decimal("0"))]),
        ),
        migrations.AlterField(
            model_name="adpayment",
            name="amount",
            field=models.DecimalField(decimal_places=4, max_digits=14, validators=[django.core.validators.MinValueValidator(decimal.Decimal("0.01"))]),
        ),
        migrations.AlterField(
            model_name="adevent",
            name="amount_charged",
            field=models.DecimalField(decimal_places=4, default=decimal.Decimal("0"), max_digits=14),
        ),
    ]
