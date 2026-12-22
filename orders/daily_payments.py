"""Daily plan advances. Cashfree I/O stays outside subscription write locks."""
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.db import transaction
from django.http import JsonResponse
from django.urls import reverse
from django.utils import timezone

from . import views
from .models import DailyAccess, DailyPayment, DailySubscription


def advance(price, fee, days):
    return ((price + fee) * days / 10).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def allocated(sub, count):
    return (sub.advance * count / sub.days).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def credit(sub):
    return allocated(sub, sub.delivered + 1) - allocated(sub, sub.delivered)


def start_order(sub, user, request):
    if not settings.CASHFREE_ENABLED:
        return views._error("Online payment is currently unavailable.", 503)
    if sub.state != "pending" or not sub.gateway_id:
        return views._error("Refresh your subscriptions before paying.", 409)
    if sub.session_id:
        return session(sub)
    payload = {
        "order_id": sub.gateway_id,
        "order_currency": "INR",
        "order_amount": float(sub.advance),
        "customer_details": {
            "customer_id": f"ramjicart_{user.pk}",
            "customer_phone": sub.phone,
            "customer_email": user.email,
        },
        "order_meta": {
            "return_url": "https://ramjicart.in/daily.html?verify=" + str(sub.pk),
            "notify_url": settings.CASHFREE_WEBHOOK_URL or request.build_absolute_uri(reverse("cashfree-webhook")),
        },
    }
    try:
        try:
            order = views._cashfree_api("POST", "/orders", payload)
        except views.CashfreeAPIError as exc:
            if exc.status_code != 409:
                raise
            order = views._cashfree_api("GET", "/orders/" + sub.gateway_id)
        token = order.get("payment_session_id")
        if not token or order.get("order_status") != "ACTIVE" or order.get("order_id") != sub.gateway_id:
            return views._error("Check your payment status before retrying.", 409)
        if not DailySubscription.objects.filter(pk=sub.pk, state="pending").update(session_id=token):
            return views._error("Refresh your subscriptions.", 409)
        sub.session_id = token
        return session(sub)
    except RuntimeError:
        return views._error("Payment could not start. Refresh and check status before retrying.", 502)


def session(sub):
    response = JsonResponse(dict(paymentSessionId=sub.session_id, cashfreeMode=settings.CASHFREE_ENVIRONMENT))
    response["Cache-Control"] = "private, no-store"
    return response


@transaction.atomic
def record(order_id, payment):
    sub = DailySubscription.objects.select_for_update().filter(gateway_id=order_id).first()
    payment_id = str(payment.get("cf_payment_id") or "")
    if not sub or not payment_id or payment.get("payment_status") != "SUCCESS":
        return False
    try:
        if payment.get("payment_currency") != "INR" or Decimal(str(payment["payment_amount"])) != sub.advance:
            return False
    except (KeyError, ArithmeticError, ValueError):
        return False
    existing = DailyPayment.objects.filter(payment_id=payment_id).first()
    if existing:
        return existing.subscription_id == sub.pk
    food = sub.plan.food
    access = DailyAccess.objects.filter(restaurant=food.restaurant, enabled=True).first()
    valid = (sub.state == "pending" and sub.next_day >= timezone.localdate()
             and access and sub.pincode in [p.strip() for p in access.pincodes.split(",")]
             and sub.plan.enabled and food.restaurant.approved and food.available
             and not food.archived and food.name == sub.title)
    DailyPayment.objects.create(subscription=sub, amount=sub.advance, payment_id=payment_id,
                                status="paid" if valid else "review")
    if sub.state == "pending":
        sub.state = "active" if valid else "review"
        sub.revision += 1
        sub.session_id = ""
        sub.save(update_fields=["state", "revision", "session_id"])
    return True


def verify(sub):
    if sub.state != "pending":
        return JsonResponse({"status": sub.state})
    path = "/orders/" + sub.gateway_id
    try:
        order = views._cashfree_api("GET", path)
        if order.get("order_id") != sub.gateway_id:
            return views._error("Payment reference mismatch.", 409)
        status = order.get("order_status")
        if status == "PAID":
            payments = views._cashfree_api("GET", path + "/payments")
            for payment in payments:
                if payment.get("payment_status") == "SUCCESS":
                    record(sub.gateway_id, payment)
        elif status in ("EXPIRED", "TERMINATED"):
            DailySubscription.objects.filter(pk=sub.pk, state="pending").update(state="cancelled", session_id="")
        sub.refresh_from_db()
        return JsonResponse({"status": sub.state})
    except RuntimeError:
        return views._error("Could not confirm payment. Check again before paying.", 502)
