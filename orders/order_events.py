import json
from functools import partial

from django.db import connections, transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import Order

ORDER_CHANGE_CHANNEL = "ramjicart_restaurant_order_changes"


def publish_restaurant_order_change(restaurant_id, order_id, using="default"):
    connection = connections[using]
    if connection.vendor != "postgresql":
        return

    payload = json.dumps(
        {"restaurant_id": restaurant_id, "order_id": order_id},
        separators=(",", ":"),
    )
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_notify(%s, %s)", [ORDER_CHANGE_CHANNEL, payload])


@receiver(post_save, sender=Order, dispatch_uid="orders.restaurant_order_sse")
def schedule_restaurant_order_change(sender, instance, using, **kwargs):
    if instance.gateway_payment_status not in {"not_required", "success"}:
        return

    transaction.on_commit(
        partial(
            publish_restaurant_order_change,
            instance.restaurant_id,
            str(instance.pk),
            using=using,
        ),
        using=using,
        robust=True,
    )


def publish_refresh(order_id, driver=None, dispatch=False, using="default"):
    connection = connections[using]
    if connection.vendor == "postgresql":
        event = {"driver": driver, "dispatch": dispatch}
        if order_id:
            event["order_id"] = str(order_id)
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_notify(%s, %s)", [ORDER_CHANGE_CHANNEL, json.dumps(event)])


@receiver(post_save, sender=Order, dispatch_uid="orders.delivery_refresh")
def delivery_refresh(sender, instance, using, **kwargs):
    if instance.order_type != Order.OrderType.DELIVERY:
        return
    dispatch = instance.status in (Order.Status.READY_FOR_PICKUP, Order.Status.ASSIGNED, Order.Status.CANCELLED)
    if dispatch or instance.delivery_partner_id:
        transaction.on_commit(partial(publish_refresh, None, instance.delivery_partner_id, dispatch, using),
                              using=using, robust=True)
