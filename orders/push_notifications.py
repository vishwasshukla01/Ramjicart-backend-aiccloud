import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction

from .firebase_service import firebase_admin_app
from .models import AccountProfile, Order

logger = logging.getLogger(__name__)

CUSTOMER_MESSAGES = {
    Order.Status.PAYMENT_PENDING: "Payment confirm hone ka intezar hai",
    Order.Status.PAID: "✅ Payment mil gaya, order confirm ho raha hai",
    Order.Status.PLACED: "✅ Order mil gaya, restaurant confirm karega",
    Order.Status.ACCEPTED: "👨‍🍳 Restaurant ne order accept kar liya",
    Order.Status.PREPARING: "🍳 Aapka khaana ban raha hai",
    Order.Status.READY_FOR_PICKUP: "✅ Aapka order ready hai",
    Order.Status.ASSIGNED: "🛵 Delivery partner assign ho gaya",
    Order.Status.PICKED_UP: "🛵 Aapka order pickup ho gaya",
    Order.Status.OUT_FOR_DELIVERY: "🛵 Aapka order raste mein hai",
    Order.Status.COMPLETED: "🎉 Delivered! Kaisa laga? Review dein",
    Order.Status.CANCELLED: "😔 Aapka order cancel ho gaya",
    Order.Status.PAYMENT_FAILED: "Payment nahi ho paya. Dobara koshish karein.",
}


def _tokens_for_user(uid, role):
    from firebase_admin import firestore

    collection = (
        firestore.client(app=firebase_admin_app())
        .collection("users")
        .document(uid)
        .collection("fcmTokens")
    )
    tokens = []
    for document in collection.stream():
        data = document.to_dict() or {}
        if data.get("role") == role and data.get("token") == document.id:
            tokens.append((document.id, document.reference))
    return tokens


def _send_to_user(uid, role, title, body, order_id=None, url=None):
    from firebase_admin import messaging

    token_documents = _tokens_for_user(uid, role)
    if not token_documents:
        return 0

    data = {"url": url or "/"}
    if order_id:
        data["orderId"] = str(order_id)
    webpush = messaging.WebpushConfig(
        headers={"TTL": "60", "Urgency": "high"},
        notification=messaging.WebpushNotification(
            title=title,
            body=body,
            icon="/assets/ramjicart-logo.png",
            tag=f"ramjicart-order-{order_id}" if order_id else "ramjicart-test",
        ),
    )
    android = messaging.AndroidConfig(
        priority="high",
        ttl=timedelta(seconds=60),
        notification=messaging.AndroidNotification(
            title=title,
            body=body,
            tag=f"ramjicart-order-{order_id}" if order_id else "ramjicart-test",
        ),
    )
    sent = 0
    for offset in range(0, len(token_documents), 500):
        batch = token_documents[offset:offset + 500]
        messages = [
            messaging.Message(
                token=token,
                notification=messaging.Notification(title=title, body=body),
                data=data,
                webpush=webpush,
                android=android,
            )
            for token, _reference in batch
        ]
        response = messaging.send_each(messages, app=firebase_admin_app())
        for (token, reference), result in zip(batch, response.responses):
            if result.success:
                sent += 1
                continue
            error_code = getattr(result.exception, "code", "")
            logger.warning(
                "FCM send failed for %s (%s): %s",
                role,
                token[-8:],
                result.exception,
            )
            if error_code in {
                "messaging/registration-token-not-registered",
                "messaging/invalid-argument",
                "invalid-argument",
            }:
                try:
                    reference.delete()
                except Exception:
                    logger.exception("Could not remove invalid FCM token %s", token[-8:])
    return sent


def _safe_send_to_user(*args, **kwargs):
    try:
        return _send_to_user(*args, **kwargs)
    except Exception:
        logger.exception("FCM delivery failed for a push recipient")
        return 0


def send_test_notification(user, role):
    profile = getattr(user, "account_profile", None)
    if not profile or not profile.firebase_uid:
        return 0
    return _send_to_user(
        profile.firebase_uid,
        role,
        "Ramjicart test notification",
        "Notifications taiyaar hain!",
    )


def _send_order_notifications(order_id, status):
    if not settings.FIREBASE_AUTH_ENABLED:
        return
    try:
        order = (
            Order.objects.select_related(
                "customer__account_profile",
                "restaurant__owner__account_profile",
            )
            .prefetch_related("items")
            .get(pk=order_id)
        )
        if status == Order.Status.PLACED:
            restaurant_owner = order.restaurant.owner
            restaurant_profile = (
                getattr(restaurant_owner, "account_profile", None)
                if restaurant_owner
                else None
            )
            if (
                restaurant_profile
                and restaurant_profile.role == AccountProfile.Role.RESTAURANT
                and restaurant_profile.firebase_uid
            ):
                _safe_send_to_user(
                    restaurant_profile.firebase_uid,
                    "restaurant",
                    "🛎️ Naya Order!",
                    (
                        f"Order #{order.daily_order_number or str(order.id)[:8]} - "
                        f"₹{order.customer_total} - {order.items.count()} items"
                    ),
                    order_id=order.id,
                    url="/restaurant/orders",
                )

        customer = order.customer
        customer_profile = (
            getattr(customer, "account_profile", None) if customer else None
        )
        if not customer_profile or not customer_profile.firebase_uid:
            return
        message_status = (
            "rejected"
            if status == Order.Status.CANCELLED and order.rejection_reason
            else status
        )
        body = (
            "😔 Restaurant order nahi le paya, paise wapas honge"
            if message_status == "rejected"
            else CUSTOMER_MESSAGES.get(status)
        )
        if body:
            _safe_send_to_user(
                customer_profile.firebase_uid,
                "customer",
                "Ramjicart order update",
                body,
                order_id=order.id,
                url=f"/orders/{order.id}",
            )
    except Exception:
        logger.exception("Could not send push notification for order %s", order_id)


def notify_order_status(order_id, status):
    if status not in CUSTOMER_MESSAGES:
        return

    def send_once():
        try:
            with transaction.atomic():
                order = Order.objects.select_for_update().get(pk=order_id)
                notified = list(order.notified_statuses or [])
                if status in notified:
                    return
                notified.append(status)
                order.notified_statuses = notified
                order.save(update_fields=["notified_statuses"])
            _send_order_notifications(order_id, status)
        except Exception:
            logger.exception(
                "Could not queue push notification for order %s status %s",
                order_id,
                status,
            )

    transaction.on_commit(send_once)
