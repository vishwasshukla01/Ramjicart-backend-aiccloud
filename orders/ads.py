"""Restaurant promotions. Money is stored in integer paise."""
from datetime import timedelta
import math
import re
from urllib.parse import urlsplit
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
import secrets
import time
from decimal import Decimal

from PIL import Image
from django.conf import settings
from django.core import signing
from django.db import transaction, IntegrityError
from django.db.models import F, Q
from django.http import JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac

from . import views, ad_media
from .models import AdCampaign, AdView, Advertiser, Order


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
    shop = ad.advertiser or ad.shop
    path = "/orders/" + ad.gateway
    api = views._cashfree_api
    try:
        if verify:
            order = api("GET", path)
        else:
            payload = dict(order_id=ad.gateway, order_currency="INR", order_amount=ad.budget // 100,
                           customer_details=dict(customer_id=(f"biz_{shop.pk}" if ad.advertiser_id else f"shop_{shop.pk}"), customer_phone=shop.phone,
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


def advertiser_panel(request):
    profile = views._account_profile(request)
    if profile and profile.role == "restaurant":
        return panel(request)
    error = views._require_role(request, "customer")
    if error:
        return error
    if not profile.approved or not request.user.is_active:
        return views._error("Account disabled.", 403)
    business = Advertiser.objects.filter(owner=request.user).first()
    if not business:
        if request.method == "GET":
            return reply(register=True, phone=profile.verified_mobile or profile.phone)
        if request.POST.get("action") != "register":
            return views._error("Create a business profile first.", 409)
        try:
            business = new_business(request)
        except (ValidationError, ValueError, KeyError, ArithmeticError, IntegrityError):
            return views._error("Check your business details, location and HTTPS website.")
    elif (request.method == "POST" and request.content_type == "multipart/form-data"
          and request.POST.get("action") not in ("cover", "remove_cover", "create")):
        return views._error("A business already exists.", 409)
    if not business.active:
        return views._error("Promotions for this business have been disabled.", 403)
    return campaigns(request, business, True)


def new_business(request):
    data = request.POST
    url = data.get("website", "").strip()
    if url:
        URLValidator(schemes=["https"])(url)
    parts = urlsplit(url)
    host = parts.hostname or ""
    if url and (not url.startswith("https://") or "@" in parts.netloc or "\\" in url
            or not re.fullmatch(r"[a-z0-9.-]+[.][a-z]{2,}", host)
            or host.endswith((".local", ".internal", ".localhost"))):
        raise ValueError
    lat, lng = Decimal(data["latitude"]), Decimal(data["longitude"])
    if not (-90 <= lat <= 90 and -180 <= lng <= 180) or not re.fullmatch(r"[6-9][0-9]{9}", data["phone"]):
        raise ValueError
    business = Advertiser(owner=request.user, name=data["name"].strip(), phone=data["phone"],
                          locality=data["locality"].strip(), website=url,
                          latitude=lat.quantize(Decimal("0.000001")), longitude=lng.quantize(Decimal("0.000001")))
    business.full_clean()
    upload = request.FILES.get("logo")
    if upload:
        if upload.size > 2*1024*1024:
            raise ValueError
        business.logo = views.compress_upload(upload, max_dimension=640)
        if not business.logo:
            raise ValueError
    business.save()
    return business


def panel(request):
    shop, error = views._restaurant_for_request(request)
    if error:
        return error
    return campaigns(request, shop, False)


def update_cover(request, shop):
    action = request.POST.get("action")
    image = None
    if action == "cover":
        upload = request.FILES.get("cover")
        if not upload or upload.size > 2 * 1024 * 1024:
            return views._error("Choose an image up to 2 MB.")
        try:
            with Image.open(upload, formats=["JPEG", "PNG", "WEBP"]) as source:
                if source.width * source.height > 16000000:
                    return views._error("Choose a photo up to 16 megapixels.")
        except (OSError, ValueError, Image.DecompressionBombError):
            return views._error("Choose a valid JPG, PNG or WebP image.")
        image = views.compress_upload(upload, max_dimension=1920)
        if not image:
            return views._error("Could not read that image.")
    with transaction.atomic():
        owner = type(shop).objects.select_for_update().get(pk=shop.pk, owner=request.user)
        old = owner.ads_cover
        owner.ads_cover = image or ""
        owner.save(update_fields=["ads_cover"])
        if old and old.name.startswith("ads-covers/"):
            transaction.on_commit(lambda: old.storage.delete(old.name), robust=True)
        shop.ads_cover = owner.ads_cover.name
    return None


def campaigns(request, shop, independent):
    if (request.method == "POST" and request.content_type == "multipart/form-data"
            and request.POST.get("action") in ("cover", "remove_cover")):
        error = update_cover(request, shop)
        if error is not None:
            return error
    owner = {"advertiser": shop} if independent else {"shop": shop}
    rows = AdCampaign.objects.filter(**owner, house=False)
    rate = getattr(settings, "AD_RATE_PAISE", 5)
    multipart = request.content_type == "multipart/form-data"
    if request.method == "POST" and (not multipart or request.POST.get("action") == "create"):
        try:
            data = request.POST if multipart else views._json_body(request)
            action = data["action"]
            if action == "create":
                title = data["headline"].strip() if independent else {"menu": "Explore our menu", "popular": "Discover our favourites",
                         "local": "Order from a local kitchen"}[data.get("creative", "menu")]
                budget, daily, radius = (int(str(data[k])) for k in ("budget", "daily", "radius"))
                if not (1 <= daily <= budget <= 10000 and 1 <= radius <= 20 and 1 <= len(title) <= 70):
                    raise ValueError
                if shop.latitude is None or shop.longitude is None:
                    return views._error("Save your shop location first.")
                placement = data.get("placement", "standard")
                if placement not in ("standard", "order", "hero"):
                    raise ValueError
                price = settings.AD_ORDER_RATE_PAISE if placement in ("order", "hero") else rate
                if str(data.get("rate")) != str(price):
                    return views._error("Price changed. Refresh first.", 409)
                limit = int(str(data.get("viewLimit", daily * 100 // price)))
                if not 1 <= limit <= daily * 100 // price:
                    return views._error("Choose a viewer limit within your daily budget.")
                kind = data.get("mediaKind", "legacy")
                if independent and not shop.website and kind in ("legacy", "link"):
                    return views._error("A website is required for linked ads.")
                try:
                    files = ad_media.prepare(kind, request.FILES.getlist("media"))
                except ValueError:
                    return views._error("Choose JPG, PNG or WebP up to 2 MB each, or H.264 MP4 up to 30 seconds and 10 MB.")
                ad_media.create(rows, files, **owner, media_kind=kind, approved=True, headline=title, radius=radius, budget=budget*100, daily=limit*price, premium=placement != "standard", hero=placement == "hero",
                            rate=price, gateway="ads_" + secrets.token_hex(14))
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
    return reply(campaignMedia=True, coverUrl=request.build_absolute_uri(shop.ads_cover.url) if shop.ads_cover else "",
                 shop=shop.name, independent=independent, rate=rate, orderRate=settings.AD_ORDER_RATE_PAISE,
                 website=shop.website if independent else "", enabled=settings.CASHFREE_ENABLED and settings.ADS_CHECKOUT_ENABLED,
                 campaigns=[dict(id=a.pk, mediaKind=a.media_kind, premium=a.premium, hero=a.hero, headline=a.headline, radius=a.radius, paid=bool(a.payment),
                                 approved=a.approved, paused=a.paused, budget=a.budget, spent=a.spent,
                                 todayViews=a.today // a.rate if a.day == timezone.localdate() else 0,
                                 daily=a.daily, rate=a.rate, views=a.spent // a.rate)
                            for a in rows.order_by("-pk")])


def eligible(ad, lat, lon, day):
    shop = ad.advertiser or ad.shop
    if not ad.approved or ad.paused:
        return False
    if ad.advertiser_id:
        if not shop.active:
            return False
    elif not (shop.approved and shop.accepting_orders):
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
            return count_view(data["ticket"], request.user, viewer, day)
        page = data.get("page", "single")
        order_id = None
        if page == "order":
            order_id = str(data["orderId"])
            order = confirmed_order(request.user, order_id)
            if not order:
                return reply(ads=[])
            prefix = "delivery_" if order["delivery_latitude"] is not None else "restaurant__"
            if order[prefix+"latitude"] is None or order[prefix+"longitude"] is None:
                return reply(ads=[])
            lat, lon = float(order[prefix+"latitude"]), float(order[prefix+"longitude"])
        elif page in ("home", "hero", "rewards", "single"):
            lat, lon = float(data["lat"]), float(data["lng"])
        else:
            raise ValueError
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError
    except (KeyError, ValueError, TypeError, OverflowError, ValidationError, signing.BadSignature, AttributeError):
        return views._error("Invalid or expired placement.")
    seen = AdView.objects.filter(viewer=viewer, day=day, cost__gt=0)
    nearby = (lat-.19, lat+.19)
    restaurants = Q(shop__approved=True, shop__accepting_orders=True, shop__latitude__range=nearby)
    businesses = Q(advertiser__active=True, advertiser__owner__is_active=True,
                   advertiser__latitude__range=nearby)
    candidates = AdCampaign.objects.select_related("shop", "advertiser").filter(
        restaurants | businesses, approved=True, paused=False
    ).exclude(advertiser__owner=request.user).exclude(shop__owner=request.user).filter(
        Q(house=True) | (~Q(shop_id__in=seen.filter(shop__isnull=False).values("shop_id")) &
                         ~Q(advertiser_id__in=seen.filter(advertiser__isnull=False).values("advertiser_id"))))
    if page == "hero":
        candidates = candidates.filter(hero=True, premium=True, house=False)
    else:
        candidates = candidates.filter(hero=False).filter(Q(house=True) | Q(premium=page == "order"))
    # Skip unpayable campaigns before loading related shops and logos.
    candidates = candidates.filter(
        Q(house=True) | (Q(payment__isnull=False, rate__gt=0,
                           budget__gte=F("spent") + F("rate"), daily__gte=F("rate"))
                          & ~Q(payment="") & (~Q(day=day) | Q(daily__gte=F("today") + F("rate"))))
    )
    paid, free = {}, {}
    for ad in candidates:
        if eligible(ad, lat, lon, day):
            (free if ad.house else paid).setdefault((ad.shop_id, ad.advertiser_id), []).append(ad)
    # Randomize businesses first so extra campaigns don't buy more rotation slots.
    selected = []
    limit = {"home": 1, "hero": 4, "rewards": 3, "order": 2, "single": 1}[page]
    for pool in (paid, free):
        keys = list(pool)
        secrets.SystemRandom().shuffle(keys)
        for key in keys:
            if len(selected) >= limit:
                break
            if pool is free and key in paid:
                continue
            ad = secrets.choice(pool[key])
            business = ad.advertiser or ad.shop
            ticket = signing.dumps([ad.pk, viewer, lat, lon, day.isoformat(), time.time(), order_id, page],
                                   salt="placement-v2") if not ad.house else ""
            selected.append(dict(shop=business.name, mediaKind=ad.media_kind, media=ad_media.urls(request, ad),
                                 website=ad.advertiser.website if ad.advertiser_id and ad.media_kind in ("legacy", "link") else "",
                                 id=ad.shop_id, headline=ad.headline, ticket=ticket, house=ad.house,
                                 image=request.build_absolute_uri(business.logo.url) if business.logo else ""))
    if page == "single":
        return reply(ad=selected[0] if selected else None)
    return reply(ads=selected)


def confirmed_order(user, order_id):
    return Order.objects.filter(pk=order_id, customer=user,
        gateway_payment_status__in=["success", "not_required"],
        created_at__gte=timezone.now()-timedelta(minutes=30)
    ).exclude(status__in=["cancelled", "payment_failed", "payment_pending"]).values(
        "delivery_latitude", "delivery_longitude", "restaurant__latitude", "restaurant__longitude").first()


def count_view(ticket, user, viewer, day):
    pk, owner, lat, lon, date, issued, order_id, page = signing.loads(ticket, salt="placement-v2", max_age=300)
    if owner != viewer or date != day.isoformat() or time.time()-issued < 1:
        return reply(counted=False)
    if order_id and not confirmed_order(user, order_id):
        return reply(counted=False)
    try:
        with transaction.atomic():
            ad = AdCampaign.objects.select_for_update(of=("self",)).select_related("shop", "advertiser").filter(pk=pk).first()
            if not ad or ad.hero != (page == "hero") or ad.premium != (bool(order_id) or page == "hero") or not eligible(ad, lat, lon, day):
                return reply(counted=False)
            cost = 0 if ad.house else ad.rate
            if ad.house:
                return reply(counted=False)
            AdView.objects.create(viewer=viewer, day=day, shop_id=ad.shop_id,
                                  advertiser_id=ad.advertiser_id, campaign=ad, cost=cost)
            ad.today = (ad.today if ad.day == day else 0) + cost
            ad.day = day
            ad.spent += cost
            ad.save(update_fields=["spent", "today", "day"])
    except IntegrityError:
        return reply(counted=False)
    return reply(counted=True)
