"""Send public campaign copy and fixed status labels. Private details stay in the authenticated inbox."""
import json
import logging
from threading import Lock
from datetime import timedelta

from django.conf import settings
from django.db.models import F
from django.utils import timezone

from .models import Delivery, Device

log = logging.getLogger(__name__)


def push_data(notice):
    from .events import MESSAGES, S

    data = {"ramjicart": "inbox", "notice": str(notice.pk)}
    if notice.kind == "offer" and notice.campaign_id:
        data.update(offerTitle=notice.campaign.title, statusText=notice.message, image=notice.campaign.image)
        return data
    if not notice.order_id:
        return data
    status = notice.kind
    label = MESSAGES.get(status)
    if status == S.PLACED and notice.key.startswith("shop:"):
        label = "New order received"
    elif status == S.ASSIGNED and notice.key.startswith("driver:"):
        label = "Delivery assigned to you"
    elif status == S.READY_FOR_PICKUP:
        label = "Your order is ready for pickup"
        if notice.message.endswith("Ready for delivery partner pickup"):
            label = "Your order is ready for the delivery partner"
    elif status == S.ACCEPTED:
        label = "Order accepted by the restaurant"
    if label:
        data["statusText"] = label
    return data


_init_lock = Lock()


def firebase_app():
    with _init_lock:
        return _firebase_app()


def _firebase_app():
    import firebase_admin
    from firebase_admin import credentials
    try:
        return firebase_admin.get_app("ramjicart-push")
    except ValueError:
        source = (json.loads(settings.FIREBASE_SERVICE_ACCOUNT_JSON)
                  if settings.FIREBASE_SERVICE_ACCOUNT_JSON else settings.FIREBASE_SERVICE_ACCOUNT_FILE)
        return firebase_admin.initialize_app(credentials.Certificate(source), name="ramjicart-push")


def send_pending(now, *, orders_only=False):
    if not settings.NOTIFICATIONS_PUSH_ENABLED:
        return
    due = Delivery.objects.filter(due__lte=now)
    if orders_only:
        due = due.filter(notice__order__isnull=False)
    batch = list(due.order_by("due", "pk").values_list("pk", flat=True)[:200])
    if not batch:
        return False
    from firebase_admin import messaging
    app = firebase_app()
    for pk in batch:
        if not Delivery.objects.filter(pk=pk, due__lte=now).update(
            due=timezone.now() + timedelta(minutes=5), attempts=F("attempts") + 1
        ):
            continue
        job = Delivery.objects.select_related("device__user", "notice").filter(pk=pk).first()
        if not job:
            continue
        notice, device = job.notice, job.device
        if notice.kind == "offer" and notice.campaign_id:
            from .models import Preference
            prefs = Preference.objects.filter(user_id=device.user_id, user__account_profile__role="customer",
                                              user__account_profile__approved=True).exclude(offer_city="")
            if notice.campaign.city:
                prefs = prefs.filter(offer_city=notice.campaign.city.strip().lower())
            if notice.campaign.pin:
                prefs = prefs.filter(offer_pin=notice.campaign.pin)
            if not prefs.exists():
                job.delete()
                continue
        if (notice.read_at or notice.recipient_id != device.user_id or not device.user.is_active
                or notice.created < now - timedelta(hours=2) or job.attempts > 5):
            job.delete()
            continue
        try:
            messaging.send(messaging.Message(
                token=device.token, data=push_data(notice),
                webpush=messaging.WebpushConfig(headers={"TTL": "300"}),
            ), app=app)
        except messaging.UnregisteredError:
            Device.objects.filter(pk=device.pk, fingerprint=device.fingerprint).delete()
        except Exception as error:
            log.warning("Push job %s failed (%s)", pk, type(error).__name__)
            Delivery.objects.filter(pk=pk).update(due=timezone.now() + timedelta(minutes=2 ** job.attempts))
        else:
            job.delete()
    return len(batch) == 200
