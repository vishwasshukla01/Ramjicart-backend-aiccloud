"""Periodic work. Run independently of the web process."""
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from orders.dispatch import LIVE_LOCATION_MAX_AGE, distance_km
from orders.models import AccountProfile, Order
from .events import admins, record
from .models import Campaign, Preference


def nearby_orders(now):
    ready = Order.objects.filter(
        status=Order.Status.READY_FOR_PICKUP, delivery_partner=None,
        order_type=Order.OrderType.DELIVERY, restaurant__approved=True,
        restaurant__latitude__isnull=False, restaurant__longitude__isnull=False,
    ).select_related("restaurant")
    grouped = {}
    for order in ready.iterator():
        grouped.setdefault(order.restaurant_id, []).append(order)
    if not grouped:
        return
    drivers = AccountProfile.objects.filter(
        approved=True, role=AccountProfile.Role.DELIVERY_PARTNER, user__is_active=True,
        location_updated_at__gte=now - LIVE_LOCATION_MAX_AGE,
        latitude__isnull=False, longitude__isnull=False,
    ).values_list("user_id", "latitude", "longitude")
    for user, lat, lng in drivers.iterator():
        for orders in grouped.values():
            shop = orders[0].restaurant
            if distance_km(lat, lng, shop.latitude, shop.longitude) <= settings.DELIVERY_DISPATCH_RADIUS_KM:
                # One alert per shop batch. Acceptance still checks live availability.
                latest = orders[0]
                record(user, f"offers:{latest.pk}", "nearby", f"Delivery available near {shop.name}"[:240], latest)


def reminders(now):
    today = timezone.localdate(now)
    active = [Order.Status.ACCEPTED, Order.Status.PREPARING]
    for order in Order.objects.filter(status__in=active, scheduled_date=today).select_related("restaurant"):
        record(order.restaurant.owner_id, f"today:{order.pk}", "scheduled",
               f"Scheduled today · #{order.daily_order_number} · {order.delivery_time_text}", order)
    for order in Order.objects.filter(
        status__in=active, accepted_at__lte=now - timedelta(minutes=30), scheduled_date=None,
    ).exclude(delivery_option="free_slot"):
        admins(order, "delay", f"Check preparation time for order #{order.daily_order_number}")


def campaigns(now):
    for pk in Campaign.objects.filter(enabled=True, scheduled__lte=now, processed=None).values_list("pk", flat=True):
        with transaction.atomic():
            campaign = Campaign.objects.select_for_update().filter(
                pk=pk, enabled=True, processed=None, scheduled__lte=now,
            ).first()
            if not campaign or not campaign.city.strip():
                continue
            users = Preference.objects.filter(
                offer_city=campaign.city.strip().lower(), user__is_active=True,
                user__account_profile__role=AccountProfile.Role.CUSTOMER,
            ).values_list("user_id", flat=True)
            for user in users.iterator():
                record(user, f"campaign:{pk}", "offer", campaign.message)
            campaign.processed = now
            campaign.save(update_fields=["processed"])
