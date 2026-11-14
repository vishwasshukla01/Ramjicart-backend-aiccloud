import decimal

import django.core.validators
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = [migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.CreateModel(
            name="Ad",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("title", models.CharField(max_length=180)),
                ("image", models.ImageField(upload_to="ads/")),
                ("link_url", models.URLField(max_length=2048)),
                ("placement", models.CharField(choices=[("HOME_BANNER", "Home banner"), ("POST_PAYMENT_FULLSCREEN", "Post payment fullscreen"), ("BOTH", "Both placements")], max_length=32)),
                ("target_pincodes", models.JSONField(blank=True, default=list, help_text="Six digit PIN codes, or [ALL].")),
                ("start_at", models.DateTimeField()),
                ("end_at", models.DateTimeField()),
                ("status", models.CharField(choices=[("DRAFT", "Draft"), ("PENDING", "Pending"), ("APPROVED", "Approved"), ("ACTIVE", "Active"), ("PAUSED", "Paused"), ("COMPLETED", "Completed"), ("REJECTED", "Rejected")], db_index=True, default="DRAFT", max_length=16)),
                ("reject_reason", models.TextField(blank=True)),
                ("advertiser_name", models.CharField(blank=True, max_length=180)),
                ("advertiser_contact", models.CharField(blank=True, max_length=180)),
                ("rate_per_view", models.DecimalField(decimal_places=4, default=decimal.Decimal("0"), max_digits=10, validators=[django.core.validators.MinValueValidator(decimal.Decimal("0"))])),
                ("rate_per_click", models.DecimalField(decimal_places=4, default=decimal.Decimal("0"), max_digits=10, validators=[django.core.validators.MinValueValidator(decimal.Decimal("0"))])),
                ("rate_per_like", models.DecimalField(decimal_places=4, default=decimal.Decimal("0"), max_digits=10, validators=[django.core.validators.MinValueValidator(decimal.Decimal("0"))])),
                ("total_budget", models.DecimalField(decimal_places=2, default=decimal.Decimal("0"), max_digits=12, validators=[django.core.validators.MinValueValidator(decimal.Decimal("0"))])),
                ("daily_budget_cap", models.DecimalField(blank=True, decimal_places=2, max_digits=12, null=True, validators=[django.core.validators.MinValueValidator(decimal.Decimal("0"))])),
                ("max_views_per_user_per_day", models.PositiveSmallIntegerField(default=3)),
                ("approved_at", models.DateTimeField(blank=True, null=True)),
                ("deleted_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("approved_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="approved_ads", to=settings.AUTH_USER_MODEL)),
            ],
            options={"indexes": [models.Index(fields=["status", "start_at", "end_at"], name="ads_active_dates_idx")], "verbose_name": "Ad", "verbose_name_plural": "Ads Manager"},
        ),
        migrations.CreateModel(
            name="AdPayment",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("amount", models.DecimalField(decimal_places=2, max_digits=12, validators=[django.core.validators.MinValueValidator(decimal.Decimal("0.01"))])),
                ("reference", models.CharField(max_length=180)),
                ("confirmed_at", models.DateTimeField(auto_now_add=True)),
                ("ad", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="payments", to="ads.ad")),
                ("confirmed_by", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="confirmed_ad_payments", to=settings.AUTH_USER_MODEL)),
            ],
            options={"constraints": [models.UniqueConstraint(fields=("ad", "reference"), name="ads_payment_reference_uniq")]},
        ),
        migrations.CreateModel(
            name="AdEvent",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("type", models.CharField(choices=[("VIEW", "View"), ("CLICK", "Click"), ("LIKE", "Like")], max_length=8)),
                ("pincode", models.CharField(blank=True, max_length=6)),
                ("device_id", models.CharField(blank=True, max_length=128)),
                ("amount_charged", models.DecimalField(decimal_places=4, default=decimal.Decimal("0"), max_digits=12)),
                ("billable", models.BooleanField(default=False)),
                ("action", models.CharField(blank=True, max_length=8)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("ad", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="events", to="ads.ad")),
                ("user", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL)),
            ],
            options={"indexes": [models.Index(fields=["ad", "type", "created_at"], name="ads_event_type_date_idx"), models.Index(fields=["ad", "device_id", "type", "created_at"], name="ads_event_device_idx"), models.Index(fields=["ad", "user", "type", "created_at"], name="ads_event_user_idx"), models.Index(fields=["pincode", "created_at"], name="ads_event_pin_date_idx")]},
        ),
        migrations.CreateModel(
            name="AdLike",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("device_id", models.CharField(blank=True, max_length=128)),
                ("identity_key", models.CharField(max_length=140)),
                ("active", models.BooleanField(default=True)),
                ("first_liked_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("ad", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="likes", to="ads.ad")),
                ("user", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
            ],
            options={"constraints": [models.UniqueConstraint(fields=("ad", "identity_key"), name="ads_like_identity_uniq")]},
        ),
    ]
