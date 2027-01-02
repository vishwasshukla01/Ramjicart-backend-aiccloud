from datetime import datetime, time, timedelta
from urllib.parse import urlencode

from django import template
from django.contrib import admin
from django.db.models import Count, Q, Sum
from django.urls import reverse
from django.utils import timezone

from orders.models import AccountProfile, Food, Order, Restaurant

register = template.Library()


def list_url(model, **params):
    url = reverse("admin:orders_%s_changelist" % model._meta.model_name)
    return url + ("?" + urlencode(params) if params else "")


@register.inclusion_tag("ramjicart/overview.html", takes_context=True)
def business_overview(context):
    request = context["request"]
    days = {"7": 7, "30": 30}.get(request.GET.get("days"), 1)
    today = timezone.localdate()
    first = today - timedelta(days=days - 1)
    start = timezone.make_aware(datetime.combine(first, time.min))
    end = timezone.make_aware(datetime.combine(today + timedelta(days=1), time.min))
    period = {"created_at__gte": start.isoformat(), "created_at__lt": end.isoformat()}
    period_cards, money, tasks = [], [], []

    def allowed(model):
        return admin.site.get_model_admin(model).has_view_or_change_permission(request)

    def task(model, label, number, **filters):
        tasks.append((label, number, list_url(model, **filters)))

    if allowed(Order):
        completed = Q(status=Order.Status.COMPLETED)
        metrics = Order.objects.filter(**period).aggregate(
            total=Count("id"),
            pickup=Count("id", filter=Q(order_type="pickup")),
            delivery=Count("id", filter=Q(order_type="delivery")),
            completed=Count("id", filter=completed),
            cancelled=Count("id", filter=Q(status=Order.Status.CANCELLED)),
            **{key: Sum(key, filter=completed, default=0) for key in (
                "customer_total", "item_total", "commission_amount", "platform_fee",
                "delivery_fee", "restaurant_payout",
            )},
        )
        for key, label, filters in [
            ("total", "All orders", {}), ("pickup", "Pickup", {"order_type": "pickup"}),
            ("delivery", "Delivery", {"order_type": "delivery"}),
            ("completed", "Completed", {"status": "completed"}),
            ("cancelled", "Cancelled", {"status": "cancelled"}),
        ]:
            period_cards.append((label, metrics[key], list_url(Order, **period, **filters)))
        for key, label in [
            ("customer_total", "Customer bills"), ("item_total", "Item sales"),
            ("restaurant_payout", "Restaurant share"), ("commission_amount", "Commission"),
            ("platform_fee", "Platform fees"), ("delivery_fee", "Delivery fees"),
        ]:
            money.append((label, f"\u20b9{metrics[key]:,.2f}"))

        queues = [
            ("New orders", {"status": "placed"}),
            ("Waiting for driver", {"status": "ready_for_pickup", "order_type": "delivery"}),
            ("Ready for collection", {"status": "ready_for_pickup", "order_type": "pickup"}),
            ("Customer no-show", {"review_reason": "no_show"}),
            ("Cash mismatch", {"review_reason": "cash"}),
            ("Restaurant delay", {"review_reason": "delay"}),
            ("Scheduled today", {"scheduled_date": today}),
            ("Accepted over 30 min", {"status": "accepted", "accepted_at__lte": timezone.now() - timedelta(minutes=30)}),
            ("Payment pending", {"status": "payment_pending"}),
            ("Payment failed", {"status": "payment_failed"}),
            ("Refund pending", {"refund_status": "pending"}),
            ("Refund failed", {"refund_status": "failed"}),
            ("Review refund", {"refund_status": "manual_review"}),
            ("Unsettled deliveries & pickups", {"status": "completed", "settlement_status": "unsettled"}),
            ("Failed settlement", {"settlement_status": "failed"}),
        ]
        counts = Order.objects.aggregate(**{
            f"q{i}": Count("id", filter=Q(**filters)) for i, (_, filters) in enumerate(queues)
        })
        for i, (label, filters) in enumerate(queues):
            task(Order, label, counts[f"q{i}"], **filters)

    if allowed(AccountProfile):
        roles = dict(AccountProfile.objects.order_by().values_list("role").annotate(n=Count("pk")))
        for role, label in AccountProfile.Role.choices:
            task(AccountProfile, label + " accounts", roles.get(role, 0), role=role)
    if allowed(Restaurant):
        venues = Restaurant.objects.aggregate(total=Count("pk"), pending=Count("pk", filter=Q(approved=False)))
        task(Restaurant, "All restaurants", venues["total"])
        task(Restaurant, "Awaiting approval", venues["pending"], approved="0")
    if allowed(Food):
        inventory = Food.objects.aggregate(total=Count("pk"), empty=Count("pk", filter=Q(stock_quantity=0)))
        task(Food, "Products", inventory["total"])
        task(Food, "Out of stock", inventory["empty"], stock_quantity="0")

    return {"days": days, "first": first, "today": today, "cards": period_cards,
            "money": money, "tasks": tasks}



@register.simple_tag(takes_context=True)
def website_traffic(context):
    from orders.models import SiteVisit
    if not context["request"].user.is_superuser:
        return {}
    now = timezone.now()
    today = timezone.localdate(now)
    return SiteVisit.objects.filter(day__gte=today - timedelta(days=1)).aggregate(
        active=Count("id", filter=Q(last_seen__gte=now - timedelta(minutes=5))),
        visitors=Count("id", filter=Q(day=today)),
        views=Sum("views", filter=Q(day=today), default=0),
        yesterday=Count("id", filter=Q(day=today - timedelta(days=1))),
    )
