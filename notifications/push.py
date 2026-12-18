"""Only send generic alerts. Order data stays behind authenticated inbox requests."""
import json
import logging
from datetime import timedelta

from django.conf import settings
from django.db.models import F
from django.utils import timezone

from .models import Delivery, Device

log = logging.getLogger(__name__)


def firebase_app():
    import firebase_admin
    from firebase_admin import credentials
    try:
        return firebase_admin.get_app("ramjicart-push")
    except ValueError:
        source = (json.loads(settings.FIREBASE_SERVICE_ACCOUNT_JSON)
                  if settings.FIREBASE_SERVICE_ACCOUNT_JSON else settings.FIREBASE_SERVICE_ACCOUNT_FILE)
        return firebase_admin.initialize_app(credentials.Certificate(source), name="ramjicart-push")


def send_pending(now):
    if not settings.NOTIFICATIONS_PUSH_ENABLED:
        return
    from firebase_admin import messaging
    app = firebase_app()
    due = Delivery.objects.filter(due__lte=now).order_by("due").values_list("pk", flat=True)[:200]
    for pk in list(due):
        if not Delivery.objects.filter(pk=pk, due__lte=now).update(
            due=timezone.now() + timedelta(minutes=5), attempts=F("attempts") + 1
        ):
            continue
        job = Delivery.objects.select_related("device__user", "notice").filter(pk=pk).first()
        if not job:
            continue
        notice, device = job.notice, job.device
        if (notice.read_at or notice.recipient_id != device.user_id or not device.user.is_active
                or notice.created < now - timedelta(hours=2) or job.attempts > 5):
            job.delete()
            continue
        try:
            messaging.send(messaging.Message(
                token=device.token, data={"ramjicart": "inbox", "notice": str(notice.pk)},
                webpush=messaging.WebpushConfig(headers={"TTL": "300"}),
            ), app=app)
        except messaging.UnregisteredError:
            Device.objects.filter(pk=device.pk, fingerprint=device.fingerprint).delete()
        except Exception as error:
            log.warning("Push job %s failed (%s)", pk, type(error).__name__)
            Delivery.objects.filter(pk=pk).update(due=timezone.now() + timedelta(minutes=2 ** job.attempts))
        else:
            job.delete()
