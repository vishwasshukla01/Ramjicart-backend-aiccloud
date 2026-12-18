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
    offer_city = models.CharField(max_length=100, blank=True, db_index=True)


class Campaign(models.Model):
    city = models.CharField(max_length=100)
    message = models.CharField(max_length=230)
    scheduled = models.DateTimeField(default=timezone.now)
    enabled = models.BooleanField(default=False)
    processed = models.DateTimeField(null=True, editable=False)

    def __str__(self):
        return self.city + " / " + self.message[:40]
