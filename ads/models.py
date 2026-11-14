from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.core.exceptions import ValidationError
from urllib.parse import urlparse


class Ad(models.Model):
    class Placement(models.TextChoices):
        HOME_BANNER = "HOME_BANNER", "Home banner"
        POST_PAYMENT_FULLSCREEN = "POST_PAYMENT_FULLSCREEN", "Post payment fullscreen"
        BOTH = "BOTH", "Both placements"

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        PENDING = "PENDING", "Pending"
        APPROVED = "APPROVED", "Approved"
        ACTIVE = "ACTIVE", "Active"
        PAUSED = "PAUSED", "Paused"
        COMPLETED = "COMPLETED", "Completed"
        REJECTED = "REJECTED", "Rejected"

    title = models.CharField(max_length=180)
    image = models.ImageField(upload_to="ads/")
    link_url = models.URLField(max_length=2048)
    placement = models.CharField(max_length=32, choices=Placement.choices)
    target_pincodes = models.JSONField(default=list, blank=True, help_text="Six digit PIN codes, or [ALL].")
    start_at = models.DateTimeField()
    end_at = models.DateTimeField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT, db_index=True)
    reject_reason = models.TextField(blank=True)
    advertiser_name = models.CharField(max_length=180, blank=True)
    advertiser_contact = models.CharField(max_length=180, blank=True)
    rate_per_view = models.DecimalField(max_digits=14, decimal_places=4, default=Decimal("0"), validators=[MinValueValidator(Decimal("0"))])
    rate_per_click = models.DecimalField(max_digits=14, decimal_places=4, default=Decimal("0"), validators=[MinValueValidator(Decimal("0"))])
    rate_per_like = models.DecimalField(max_digits=14, decimal_places=4, default=Decimal("0"), validators=[MinValueValidator(Decimal("0"))])
    total_budget = models.DecimalField(max_digits=14, decimal_places=4, default=Decimal("0"), validators=[MinValueValidator(Decimal("0"))])
    daily_budget_cap = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True, validators=[MinValueValidator(Decimal("0"))])
    max_views_per_user_per_day = models.PositiveSmallIntegerField(default=3)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="approved_ads")
    approved_at = models.DateTimeField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["status", "start_at", "end_at"], name="ads_active_dates_idx")]
        verbose_name = "Ad"
        verbose_name_plural = "Ads Manager"

    def clean(self):
        scheme = urlparse(self.link_url or "").scheme.lower()
        if scheme not in {"http", "https"}:
            raise ValidationError({"link_url": "Ad link must use http or https."})
        if self.start_at and self.end_at and self.end_at <= self.start_at:
            raise ValidationError({"end_at": "End time must be after start time."})
        pins = self.target_pincodes or []
        if not isinstance(pins, list) or any(pin != "ALL" and not (isinstance(pin, str) and len(pin) == 6 and pin.isdigit()) for pin in pins):
            raise ValidationError({"target_pincodes": "Use six digit PIN codes or [ALL]."})

    def __str__(self):
        return self.title


class AdPayment(models.Model):
    ad = models.ForeignKey(Ad, related_name="payments", on_delete=models.PROTECT)
    amount = models.DecimalField(max_digits=14, decimal_places=4, validators=[MinValueValidator(Decimal("0.01"))])
    reference = models.CharField(max_length=180)
    confirmed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="confirmed_ad_payments")
    confirmed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["ad", "reference"], name="ads_payment_reference_uniq")]


class AdEvent(models.Model):
    class Type(models.TextChoices):
        VIEW = "VIEW", "View"
        CLICK = "CLICK", "Click"
        LIKE = "LIKE", "Like"

    ad = models.ForeignKey(Ad, related_name="events", on_delete=models.PROTECT)
    type = models.CharField(max_length=8, choices=Type.choices)
    pincode = models.CharField(max_length=6, blank=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    device_id = models.CharField(max_length=128, blank=True)
    amount_charged = models.DecimalField(max_digits=14, decimal_places=4, default=Decimal("0"))
    billable = models.BooleanField(default=False)
    action = models.CharField(max_length=8, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["ad", "type", "created_at"], name="ads_event_type_date_idx"),
            models.Index(fields=["ad", "device_id", "type", "created_at"], name="ads_event_device_idx"),
            models.Index(fields=["ad", "user", "type", "created_at"], name="ads_event_user_idx"),
            models.Index(fields=["pincode", "created_at"], name="ads_event_pin_date_idx"),
        ]


class AdLike(models.Model):
    ad = models.ForeignKey(Ad, related_name="likes", on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE)
    device_id = models.CharField(max_length=128, blank=True)
    identity_key = models.CharField(max_length=140)
    active = models.BooleanField(default=True)
    first_liked_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["ad", "identity_key"], name="ads_like_identity_uniq")]
