"""Restaurant promotions. Money is stored in integer paise."""
import math
import secrets
import time
from decimal import Decimal

from django.conf import settings
from django.core import signing
from django.db import transaction, IntegrityError
from django.db.models import Q
from django.http import JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac

from . import views
from .models import AdCampaign, AdView


def reply(**data):
    response = JsonResponse(data)
    response["Cache-Control"] = "private, no-store"
    return response


@transaction.atomic
def record(reference, payment):
    ad = AdCampaign.objects.select_for_update().filter(gateway=reference, house=False).first()
    pid = str(payment.get("cf_payment_id") or "")
    if not ad or not pid or payment.get("payment_status") != "SUCCESS" or payment.get("payment_currency") != "INR":
        return False
    try:
        if Decimal(str(payment["payment_amount"])) != Decimal(ad.budget) / 100:
            return False
    except (ArithmeticError, KeyError, ValueError):
        return False
    if ad.payment:
        return ad.payment == pid
    if AdCampaign.objects.filter(payment=pid).exists():
        return False
    ad.payment = pid
    ad.save(update_fields=["payment"])
    return True


def checkout(request, ad, verify):
    if not settings.CASHFREE_ENABLED or not getattr(settings, "ADS_CHECKOUT_ENABLED", False):
        return views._error("Ad payments are not enabled.", 503)
    if ad.payment:
        return reply(paid=True)
    if not ad.approved and not verify:
        return views._error("This promotion is disabled.", 403)
    shop = ad.shop
    path = "/orders/" + ad.gateway
    api = views._cashfree_api
    try:
        if verify:
            order = api("GET", path)
        else:
            payload = dict(order_id=ad.gateway, order_currency="INR", order_amount=ad.budget // 100,
                           customer_details=dict(customer_id=f"shop_{shop.pk}", customer_phone=shop.phone,
                                                 customer_email=request.user.email),
                           order_meta=dict(return_url=f"https://ramjicart.in/ads.html?verify={ad.pk}",
                                           notify_url=settings.CASHFREE_WEBHOOK_URL or
                                           request.build_absolute_uri(reverse("cashfree-webhook"))))
            try:
                order = api("POST", "/orders", payload)
            except views.CashfreeAPIError as exc:
                if exc.status_code != 409:
                    raise
                order = api("GET", path)
        if order.get("order_id") != ad.gateway:
            return views._error("Payment reference mismatch.", 409)
        if order.get("order_status") == "PAID":
            for p in api("GET", path + "/payments"):
                if record(ad.gateway, p):
                    return reply(paid=True)
            return views._error("Payment needs review. Do not pay again.", 409)
        if verify:
            return reply(paid=False, status=order.get("order_status"))
        if order.get("order_status") == "ACTIVE" and order.get("payment_session_id"):
            return reply(paymentSessionId=order["payment_session_id"], cashfreeMode=settings.CASHFREE_ENVIRONMENT)
    except RuntimeError:
        return views._error("Check payment status before retrying.", 502)
    return views._error("Payment session unavailable. Contact support.", 409)


def panel(request):
    shop, error = views._restaurant_for_request(request)
    if error:
        return error
    rows = AdCampaign.objects.filter(shop=shop, house=False)
    rate = getattr(settings, "AD_RATE_PAISE", 5)
    if request.method == "POST":
        try:
            data = views._json_body(request)
            action = data["action"]
            if action == "create":
                title = {"menu": "Explore our menu", "popular": "Discover our favourites",
                         "local": "Order from a local kitchen"}[data.get("creative", "menu")]
                budget, daily, radius = (int(str(data[k])) for k in ("budget", "daily", "radius"))
                if not (1 <= daily <= budget <= 10000 and 1 <= radius <= 20 and 1 <= len(title) <= 70):
                    raise ValueError
                if shop.latitude is None or shop.longitude is None:
                    return views._error("Save your shop location first.")
                if data.get("rate") != rate:
                    return views._error("Price changed. Refresh first.", 409)
                limit = int(str(data.get("viewLimit", daily * 100 // rate)))
                if not 1 <= limit <= daily * 100 // rate:
                    return views._error("Choose a viewer limit within your daily budget.")
                rows.create(shop=shop, approved=True, headline=title, radius=radius, budget=budget*100, daily=limit*rate,
                            rate=rate, gateway="ads_" + secrets.token_hex(14))
            else:
                ad = rows.get(pk=int(data["id"]))
                if action in ("pay", "verify"):
                    return checkout(request, ad, action == "verify")
                if action == "limit":
                    limit = int(str(data["viewLimit"]))
                    if not 1 <= limit <= ad.budget // ad.rate:
                        return views._error("Viewer limit exceeds campaign budget.")
                    rows.filter(pk=ad.pk).update(daily=limit * ad.rate)
                elif action not in ("pause", "resume"):
                    raise ValueError
                else:
                    rows.filter(pk=ad.pk).update(paused=action == "pause")
        except (AdCampaign.DoesNotExist, ValueError, TypeError, KeyError, AttributeError, OverflowError):
            return views._error("Invalid campaign or settings.")
    return reply(shop=shop.name, rate=rate, enabled=settings.CASHFREE_ENABLED and settings.ADS_CHECKOUT_ENABLED,
                 campaigns=[dict(id=a.pk, headline=a.headline, radius=a.radius, paid=bool(a.payment),
                                 approved=a.approved, paused=a.paused, budget=a.budget, spent=a.spent,
                                 todayViews=a.today // a.rate if a.day == timezone.localdate() else 0,
                                 daily=a.daily, rate=a.rate, views=a.spent // a.rate)
                            for a in rows.order_by("-pk")])


def eligible(ad, lat, lon, day):
    shop = ad.shop
    if not (ad.approved and not ad.paused and shop.approved and shop.accepting_orders):
        return False
    if shop.latitude is None or shop.longitude is None:
        return False
    x, y = math.radians(lat), math.radians(float(shop.latitude))
    d = math.sin((x-y)/2)**2 + math.cos(x)*math.cos(y)*math.sin(math.radians(lon-float(shop.longitude))/2)**2
    if d > math.sin(ad.radius / 12742)**2:
        return False
    return ad.house or (ad.payment and ad.rate > 0 and ad.spent + ad.rate <= ad.budget
                        and (ad.today if ad.day == day else 0) + ad.rate <= ad.daily)


def placement(request):
    error = views._require_role(request, "customer")
    if error:
        return error
    day = timezone.localdate()
    viewer = salted_hmac("ad-view", str(request.user.pk), algorithm="sha256").hexdigest()
    try:
        data = views._json_body(request)
        if "ticket" in data:
            return count_view(data["ticket"], viewer, day)
        lat, lon = float(data["lat"]), float(data["lng"])
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError
    except (KeyError, ValueError, TypeError, OverflowError, signing.BadSignature, AttributeError):
        return views._error("Invalid or expired placement.")
    seen = AdView.objects.filter(viewer=viewer, day=day, cost__gt=0).values("shop_id")
    candidates = AdCampaign.objects.select_related("shop").filter(
        approved=True, paused=False, shop__approved=True, shop__accepting_orders=True,
        shop__latitude__range=(lat-.19, lat+.19)).filter(Q(house=True) | ~Q(shop_id__in=seen))
    paid, free = {}, {}
    for ad in candidates:
        if eligible(ad, lat, lon, day):
            (free if ad.house else paid).setdefault(ad.shop_id, []).append(ad)
    pool = paid or free
    if not pool:
        return reply(ad=None)
    ad = secrets.choice(secrets.choice(list(pool.values())))
    ticket = signing.dumps([ad.pk, viewer, lat, lon, day.isoformat(), time.time()], salt="homepage-ad")
    return reply(ad=dict(shop=ad.shop.name, id=ad.shop_id, headline=ad.headline,
                         image=views._restaurant_logo_url(ad.shop), ticket=ticket, house=ad.house))


def count_view(ticket, viewer, day):
    pk, owner, lat, lon, date, issued = signing.loads(ticket, salt="homepage-ad", max_age=300)
    if owner != viewer or date != day.isoformat() or time.time()-issued < 2:
        return reply(counted=False)
    try:
        with transaction.atomic():
            ad = AdCampaign.objects.select_for_update().select_related("shop").filter(pk=pk).first()
            if not ad or not eligible(ad, lat, lon, day):
                return reply(counted=False)
            cost = 0 if ad.house else ad.rate
            if ad.house:
                return reply(counted=False)
            AdView.objects.create(viewer=viewer, day=day, shop=ad.shop, campaign=ad, cost=cost)
            ad.today = (ad.today if ad.day == day else 0) + cost
            ad.day = day
            ad.spent += cost
            ad.save(update_fields=["spent", "today", "day"])
    except IntegrityError:
        return reply(counted=False)
    return reply(counted=True)
