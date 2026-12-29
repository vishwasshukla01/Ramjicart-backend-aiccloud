"""Order events are recorded locally. No HTTP calls in request transactions."""
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from orders.inventory import low_stock
from orders.models import AccountProfile, Order
from .models import Delivery, Device, Notice
from .wake import wake_after_commit

S = Order.Status
MESSAGES = {
    S.PLACED: "Order placed",
    S.ACCEPTED: "Restaurant accepted your order",
    S.PREPARING: "Your order is being prepared",
    S.READY_FOR_PICKUP: "Ready for collection",
    S.ASSIGNED: "Delivery partner assigned",
    S.PICKED_UP: "Your order has been picked up",
    S.OUT_FOR_DELIVERY: "Your order is on the way",
    S.COMPLETED: "Order completed",
    S.CANCELLED: "Order cancelled",
    S.PAYMENT_FAILED: "Payment failed or expired",
}


@transaction.atomic
def record(user_id, key, kind, message, order=None, *, campaign=None):
    if not user_id:
        return
    notice, created = Notice.objects.get_or_create(
        recipient_id=user_id, key=key,
        defaults={"kind": kind, "message": message, "order": order, "campaign": campaign},
    )
    if created and settings.NOTIFICATIONS_PUSH_ENABLED:
        queued = Delivery.objects.bulk_create([
            Delivery(notice=notice, device_id=pk)
            for pk in Device.objects.filter(user_id=user_id).values_list("pk", flat=True)
        ], ignore_conflicts=True)
        if queued and order is not None and kind not in {"nearby", "scheduled", "delay"}:
            wake_after_commit()
    return notice


def admins(order, kind, text):
    for pk in get_user_model().objects.filter(is_active=True, is_superuser=True).values_list("pk", flat=True):
        record(pk, f"admin:{order.pk}:{kind}", kind, text, order)


@receiver(post_save, sender=Order, dispatch_uid="notifications.order")
def notify_order(sender, instance, created, raw, update_fields, **kwargs):
    if raw:
        return
    order = instance
    status = order.status
    ref = "#" + str(order.daily_order_number or str(order.pk)[:8])
    if (not update_fields or "refund_status" in update_fields) and order.refund_status in {
        "success", "pending", "failed", "manual_review"
    }:
        kind = "refund_" + order.refund_status
        label = {"success": "Refund successful", "pending": "Refund requested",
                 "failed": "Refund needs attention", "manual_review": "Refund under review"}
        text = f"{ref} · {label[order.refund_status]}"
        record(order.customer_id, f"{order.pk}:{kind}", kind, text, order)
        if order.refund_status != "success":
            admins(order, kind, text)
    if update_fields and "status" not in update_fields:
        return
    if status not in MESSAGES:
        return
    if status != S.PAYMENT_FAILED and order.gateway_payment_status not in {"not_required", "success"}:
        return
    text = MESSAGES[status]
    if status == S.READY_FOR_PICKUP and order.order_type == Order.OrderType.DELIVERY:
        text = "Ready for delivery partner pickup"
        # Drivers may have devices even when the buyer has none.
        wake_after_commit(dispatch=True)
    record(order.customer_id, f"{order.pk}:{status}", status, f"{ref} · {text}", order)
    if status == S.PAYMENT_FAILED:
        admins(order, status, f"{ref} · {text}")
        return
    if status in {S.PLACED, S.CANCELLED, S.ASSIGNED, S.COMPLETED}:
        shop = order.restaurant
        if shop.approved:
            record(shop.owner_id, f"shop:{order.pk}:{status}", status,
                   f"{ref} · " + ("New order" if status == S.PLACED else text), order)
    if order.delivery_partner_id and status in {S.ASSIGNED, S.CANCELLED, S.COMPLETED}:
        record(order.delivery_partner.user_id, f"driver:{order.pk}:{status}", status,
               f"{ref} · " + ("Delivery assigned to you" if status == S.ASSIGNED else text), order)


@receiver(post_save, sender=AccountProfile, dispatch_uid="notifications.registration")
def notify_registration(sender, instance, created, raw, **kwargs):
    if raw or not created or instance.role == AccountProfile.Role.CUSTOMER:
        return
    for pk in get_user_model().objects.filter(is_active=True, is_superuser=True).values_list("pk", flat=True):
        record(pk, f"registration:{instance.pk}", "registration",
               f"New {instance.get_role_display().lower()} registration")


@receiver(low_stock, dispatch_uid="notifications.stock")
def notify_low_stock(sender, food, order, **kwargs):
    record(order.restaurant.owner_id, f"stock:{order.pk}:{food.pk}", "stock",
           f"Check stock for {food.name}. Remaining: {food.stock_quantity} {food.quantity_unit}", order)
