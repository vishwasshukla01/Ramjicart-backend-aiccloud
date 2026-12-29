from django.conf import settings
from django.db import models
from django.utils import timezone


class Notice(models.Model):
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    key = models.CharField(max_length=120)
    kind = models.CharField(max_length=36)
    message = models.CharField(max_length=250)
    order = models.ForeignKey("orders.Order", null=True, on_delete=models.CASCADE)
    created = models.DateTimeField(auto_now_add=True)
    campaign = models.ForeignKey("Campaign", null=True, on_delete=models.SET_NULL, editable=False)
    clicked = models.DateTimeField(null=True, editable=False)
    read_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["recipient", "key"], name="notice_once")]
        indexes = [
            models.Index(fields=["recipient", "-id"]),
            models.Index(fields=["recipient", "read_at"]),
        ]

    def __str__(self):
        return self.message


class Device(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    token = models.TextField(editable=False)
    fingerprint = models.CharField(max_length=64, unique=True)
    updated = models.DateTimeField(auto_now=True)


class Delivery(models.Model):
    notice = models.ForeignKey(Notice, on_delete=models.CASCADE)
    device = models.ForeignKey(Device, on_delete=models.CASCADE)
    attempts = models.PositiveSmallIntegerField(default=0)
    due = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["notice", "device"], name="device_notice_once")]


class Preference(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    offer_pin = models.CharField(max_length=6, blank=True)
    offer_city = models.CharField(max_length=100, blank=True, db_index=True)


class Campaign(models.Model):
    title = models.CharField(max_length=60, default="Ramjicart")
    city = models.CharField(max_length=100, blank=True, help_text="Blank includes all subscribed cities.")
    pin = models.CharField(max_length=6, blank=True, help_text="Optional six-digit subscriber PIN.")
    inactive_days = models.PositiveSmallIntegerField(default=0, help_text="Only previous buyers with no completed order placed in this many days. 0 includes everyone.")
    link = models.CharField(max_length=300, default="/", help_text="Ramjicart path starting with /")
    image = models.URLField(blank=True, max_length=400, help_text="Public HTTPS image URL")
    weekly = models.BooleanField(default=False, help_text="Repeat every seven days until paused.")

    def clean(self):
        import re
        from django.core.exceptions import ValidationError
        if self.pin and not re.fullmatch(r"[1-9][0-9]{5}", self.pin):
            raise ValidationError({"pin": "Invalid PIN"})
        if not re.fullmatch(r"/(?!/)[A-Za-z0-9_./?&=%+#~-]*", self.link) or self.link.startswith("/#offer-"):
            raise ValidationError({"link": "Use a local page path."})
        if self.image and not self.image.startswith("https://"):
            raise ValidationError({"image": "Use HTTPS."})

    message = models.CharField(max_length=230)
    scheduled = models.DateTimeField(default=timezone.now)
    enabled = models.BooleanField(default=False)
    processed = models.DateTimeField(null=True, editable=False)

    def __str__(self):
        return self.city + " / " + self.message[:40]
