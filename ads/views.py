import csv
import json
import random
import re
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from django.core.exceptions import ValidationError
from django.core import signing
from django.db import IntegrityError
from urllib.parse import urlparse

from django.db import transaction
from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncDate
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from rest_framework.decorators import api_view, authentication_classes, parser_classes, permission_classes, throttle_classes
from rest_framework.authentication import SessionAuthentication
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAdminUser
from rest_framework.throttling import SimpleRateThrottle

from orders.image_utils import compress_upload
from .money import money
from .models import Ad, AdEvent, AdLike, AdPayment


class AdsPublicThrottle(SimpleRateThrottle):
    scope = "ads_public"

    def get_cache_key(self, request, view):
        try:
            user = request.user
            ident = user.pk if user.is_authenticated else self.get_ident(request)
            return self.cache_format % {"scope": self.scope, "ident": ident}
        except Exception:
            try:
                ident = self.get_ident(request)
                return self.cache_format % {"scope": self.scope, "ident": ident}
            except Exception:
                return None

    def allow_request(self, request, view):
        try:
            return super().allow_request(request, view)
        except Exception:
            return True


class AdsEventsThrottle(SimpleRateThrottle):
    scope = "ads_events"

    def get_cache_key(self, request, view):
        try:
            user = request.user
            ident = user.pk if user.is_authenticated else self.get_ident(request)
            return self.cache_format % {"scope": self.scope, "ident": ident}
        except Exception:
            try:
                ident = self.get_ident(request)
                return self.cache_format % {"scope": self.scope, "ident": ident}
            except Exception:
                return None

    def allow_request(self, request, view):
        try:
            return super().allow_request(request, view)
        except Exception:
            return True


def _payload(request):
    if request.content_type and "multipart/form-data" in request.content_type:
        data = request.POST.dict()
        for key in ("target_pincodes",):
            if data.get(key):
                try:
                    data[key] = json.loads(data[key])
                except (TypeError, ValueError):
                    data[key] = [part.strip() for part in data[key].split(",") if part.strip()]
        return data
    try:
        return json.loads(request.body or "{}")
    except (TypeError, ValueError):
        return {}


def _url_is_safe(value):
    parsed = urlparse(str(value or "").strip())
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


def _ad_json(ad, request=None):
    image = ad.image.url if ad.image else ""
    if image and request:
        image = request.build_absolute_uri(image)
    if request and request.user.is_authenticated:
        identity_key = f"user:{request.user.pk}"
    elif request:
        device_id = request.query_params.get("device_id", "")[:128]
        identity_key = f"device:{device_id}"
    else:
        identity_key = ""
    view_token = signing.dumps({
        "ad": ad.pk,
        "identity": identity_key,
        "issued_ms": int(timezone.now().timestamp() * 1000),
    }, salt="ads.view", compress=True) if request and request.path == "/api/ads" else ""
    return {
        "id": ad.pk, "title": ad.title, "image": image, "link_url": ad.link_url,
        "placement": ad.placement, "target_pincodes": ad.target_pincodes,
        "start_at": ad.start_at.isoformat(), "end_at": ad.end_at.isoformat(),
        "status": ad.status, "advertiser_name": ad.advertiser_name,
        "advertiser_contact": ad.advertiser_contact,
        "rate_per_view": str(money(ad.rate_per_view)), "rate_per_click": str(money(ad.rate_per_click)),
        "rate_per_like": str(money(ad.rate_per_like)), "total_budget": str(money(ad.total_budget)),
        "daily_budget_cap": str(money(ad.daily_budget_cap)) if ad.daily_budget_cap is not None else None,
        "max_views_per_user_per_day": ad.max_views_per_user_per_day,
        "likes": ad.likes.filter(active=True).count(),
        "liked": bool(identity_key and ad.likes.filter(identity_key=identity_key, active=True).exists()),
        "view_token": view_token,
    }


def _confirmed(ad):
    return money(ad.payments.aggregate(value=Sum("amount"))["value"] or Decimal("0"))


def _spent(ad, *, since=None):
    events = ad.events.all()
    if since is not None:
        events = events.filter(created_at__gte=since)
    return money(events.aggregate(value=Sum("amount_charged"))["value"] or Decimal("0"))


def _remaining(ad):
    budget = money(min(money(ad.total_budget), _confirmed(ad)))
    return money(budget - _spent(ad))


def _identity(request, data):
    user = request.user if request.user.is_authenticated else None
    device_id = str(data.get("device_id", "")).strip()[:128]
    identity_key = f"user:{user.pk}" if user else f"device:{device_id}"
    return user, device_id, identity_key


@never_cache
@api_view(["GET"])
@permission_classes([AllowAny])
@throttle_classes([AdsPublicThrottle])
def public_ads(request):
    placement = request.query_params.get("placement", "").upper()
    pincode = request.query_params.get("pincode", "").strip()
    if placement not in {"HOME_BANNER", "POST_PAYMENT_FULLSCREEN", "OFFERS"}:
        return JsonResponse({"detail": "Valid placement is required."}, status=400)
    if pincode and not re.fullmatch(r"\d{6}", pincode):
        return JsonResponse({"detail": "Enter a valid 6-digit PIN code."}, status=400)
    now = timezone.now()
    ads = list(Ad.objects.filter(
        status=Ad.Status.ACTIVE, deleted_at__isnull=True,
        start_at__lte=now, end_at__gte=now,
    ).filter(placement__in=([Ad.Placement.HOME_BANNER, Ad.Placement.POST_PAYMENT_FULLSCREEN, Ad.Placement.BOTH] if placement == "OFFERS" else [placement, Ad.Placement.BOTH])))
    device_id = request.query_params.get("device_id", "")[:128]
    identity_filter = {"user": request.user} if request.user.is_authenticated else {"device_id": device_id}
    out = []
    for ad in ads:
        pins = ad.target_pincodes if isinstance(ad.target_pincodes, list) else []
        if "ALL" not in [str(pin).upper() for pin in pins] and (not pincode or pincode not in pins):
            continue
        if _remaining(ad) <= 0:
            Ad.objects.filter(pk=ad.pk, status=Ad.Status.ACTIVE).update(status=Ad.Status.COMPLETED)
            continue
        if ad.daily_budget_cap is not None and _spent(ad, since=timezone.localtime(now).replace(hour=0, minute=0, second=0, microsecond=0)) >= ad.daily_budget_cap:
            continue
        if device_id or request.user.is_authenticated:
            count = ad.events.filter(type=AdEvent.Type.VIEW, billable=True, created_at__date=timezone.localdate(), **identity_filter).count()
            if count >= ad.max_views_per_user_per_day:
                continue
        out.append(_ad_json(ad, request))
    random.shuffle(out)
    response = JsonResponse({"ads": out})
    response["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@never_cache
@api_view(["POST"])
@permission_classes([AllowAny])
@parser_classes([JSONParser])
@throttle_classes([AdsEventsThrottle])
def track_event(request, ad_id):
    data = request.data
    event_type = str(data.get("type", "")).upper()
    if event_type not in AdEvent.Type.values:
        return JsonResponse({"detail": "Event type must be VIEW, CLICK, or LIKE."}, status=400)
    if request.user.is_authenticated and request.user.is_staff:
        return JsonResponse({"recorded": False, "reason": "admin event ignored"})
    user, device_id, identity_key = _identity(request, data)
    if not user and not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", device_id):
        return JsonResponse({"detail": "A valid anonymous device_id is required."}, status=400)
    pincode = str(data.get("pincode", "")).strip()
    if pincode and not re.fullmatch(r"\d{6}", pincode):
        return JsonResponse({"detail": "Enter a valid 6-digit PIN code."}, status=400)
    try:
        duration_ms = int(data.get("duration_ms", 0))
    except (TypeError, ValueError):
        duration_ms = 0
    now = timezone.now()
    valid_view_token = False
    if event_type == AdEvent.Type.VIEW:
        try:
            token = signing.loads(str(data.get("view_token", "")), salt="ads.view", max_age=3600)
            valid_view_token = (
                token.get("ad") == ad_id
                and token.get("identity") == identity_key
                and 1000 <= int(now.timestamp() * 1000) - int(token.get("issued_ms", 0)) <= 3600000
            )
        except (signing.BadSignature, TypeError, ValueError, AttributeError):
            valid_view_token = False
    with transaction.atomic():
        ad = Ad.objects.select_for_update().filter(pk=ad_id, deleted_at__isnull=True).first()
        if not ad:
            return JsonResponse({"detail": "Ad not found."}, status=404)
        active = ad.status == Ad.Status.ACTIVE and ad.start_at <= now <= ad.end_at
        pins = ad.target_pincodes if isinstance(ad.target_pincodes, list) else []
        pin_matches = "ALL" in [str(pin).upper() for pin in pins] or bool(pincode and pincode in pins)
        window = timedelta(minutes=30) if event_type == AdEvent.Type.VIEW else timedelta(minutes=10)
        identity_query = {"user": user} if user else {"device_id": device_id}
        duplicate = False
        if event_type in {AdEvent.Type.VIEW, AdEvent.Type.CLICK}:
            duplicate = ad.events.filter(type=event_type, billable=True, created_at__gte=now - window, **identity_query).exists()
        like, created = (None, False)
        if event_type == AdEvent.Type.LIKE and active and pin_matches:
            like, created = AdLike.objects.get_or_create(
                ad=ad, identity_key=identity_key,
                defaults={"user": user, "device_id": device_id, "active": True},
            )
            if not created and not like.active:
                like.active = True
                like.save(update_fields=["active", "updated_at"])
        billable = active and not duplicate
        if event_type == AdEvent.Type.VIEW:
            billable = billable and duration_ms >= 1000 and valid_view_token
        if event_type == AdEvent.Type.LIKE and not created:
            billable = False
        if event_type == AdEvent.Type.VIEW:
            views_today = ad.events.filter(type=AdEvent.Type.VIEW, billable=True, created_at__date=timezone.localdate(), **identity_query).count()
            if views_today >= ad.max_views_per_user_per_day:
                billable = False
        billable = billable and pin_matches
        rate = money({
            AdEvent.Type.VIEW: ad.rate_per_view,
            AdEvent.Type.CLICK: ad.rate_per_click,
            AdEvent.Type.LIKE: ad.rate_per_like,
        }[event_type])
        billable = billable and _remaining(ad) >= rate
        charge = money(rate if billable else Decimal("0"))
        today_start = timezone.localtime(now).replace(hour=0, minute=0, second=0, microsecond=0)
        if charge and ad.daily_budget_cap is not None and money(_spent(ad, since=today_start) + charge) > money(ad.daily_budget_cap):
            charge = money(0)
            billable = False
        AdEvent.objects.create(
            ad=ad, type=event_type, pincode=pincode, user=user,
            device_id=device_id, amount_charged=charge,
            billable=billable,
            action="like" if event_type == AdEvent.Type.LIKE else "",
        )
        remaining = _remaining(ad)
        if active and remaining <= 0:
            ad.status = Ad.Status.COMPLETED
            ad.save(update_fields=["status", "updated_at"])
    return JsonResponse({"recorded": True, "billable": billable, "amount_charged": str(money(charge)), "remaining_budget": str(money(max(remaining, Decimal("0"))))})


@never_cache
@api_view(["POST"])
@permission_classes([AllowAny])
@parser_classes([JSONParser])
@throttle_classes([AdsEventsThrottle])
def unlike_ad(request, ad_id):
    data = request.data
    if request.user.is_authenticated and request.user.is_staff:
        return JsonResponse({"recorded": False, "reason": "admin event ignored"})
    user, device_id, identity_key = _identity(request, data)
    if not user and not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", device_id):
        return JsonResponse({"detail": "A valid anonymous device_id is required."}, status=400)
    pincode = str(data.get("pincode", "")).strip()
    if pincode and not re.fullmatch(r"\d{6}", pincode):
        return JsonResponse({"detail": "Enter a valid 6-digit PIN code."}, status=400)
    with transaction.atomic():
        ad = Ad.objects.select_for_update().filter(pk=ad_id, deleted_at__isnull=True).first()
        if not ad:
            return JsonResponse({"detail": "Ad not found."}, status=404)
        like = AdLike.objects.filter(ad=ad, identity_key=identity_key, active=True).first()
        if like:
            like.active = False
            like.save(update_fields=["active", "updated_at"])
        AdEvent.objects.create(ad=ad, type=AdEvent.Type.LIKE, pincode=pincode, user=user, device_id=device_id, action="unlike")
    return JsonResponse({"liked": False, "refunded": False})


@api_view(["GET", "POST"])
@parser_classes([MultiPartParser, FormParser, JSONParser])
@permission_classes([IsAdminUser])
@authentication_classes([SessionAuthentication])
def admin_ads(request):
    if request.method == "GET":
        ads = Ad.objects.filter(deleted_at__isnull=True)
        status = request.query_params.get("status")
        if status:
            ads = ads.filter(status=status)
        return JsonResponse({"ads": [_ad_json(ad, request) for ad in ads.order_by("-created_at")]})
    data = _payload(request)
    if not _url_is_safe(data.get("link_url")):
        return JsonResponse({"detail": "Ad link must use http or https."}, status=400)
    pins = data.get("target_pincodes", ["ALL"])
    if not isinstance(pins, list) or any(pin != "ALL" and not (isinstance(pin, str) and re.fullmatch(r"\d{6}", pin)) for pin in pins):
        return JsonResponse({"detail": "Use six digit PIN codes or [ALL]."}, status=400)
    uploaded = request.FILES.get("image")
    compressed = compress_upload(uploaded, max_dimension=1280) if uploaded else None
    if not compressed:
        return JsonResponse({"detail": "Upload a valid ad image."}, status=400)
    try:
        ad = Ad(
            title=str(data.get("title", "")).strip(), link_url=data["link_url"],
            placement=data.get("placement", Ad.Placement.HOME_BANNER),
            target_pincodes=pins,
            start_at=data["start_at"], end_at=data["end_at"],
            advertiser_name=data.get("advertiser_name", ""),
            advertiser_contact=data.get("advertiser_contact", ""),
            status=Ad.Status.PENDING,
        )
        ad.image = compressed
        if not ad.title:
            raise ValidationError("Title is required.")
        ad.full_clean()
        ad.save()
    except (KeyError, TypeError, ValueError, ValidationError):
        return JsonResponse({"detail": "Title, placement, and valid start/end dates are required."}, status=400)
    return JsonResponse(_ad_json(ad, request), status=201)


@api_view(["GET", "PATCH", "DELETE"])
@parser_classes([MultiPartParser, FormParser, JSONParser])
@permission_classes([IsAdminUser])
@authentication_classes([SessionAuthentication])
def admin_ad_detail(request, ad_id):
    ad = Ad.objects.filter(pk=ad_id, deleted_at__isnull=True).first()
    if not ad:
        return JsonResponse({"detail": "Ad not found."}, status=404)
    if request.method == "GET":
        return JsonResponse(_ad_json(ad, request))
    if request.method == "DELETE":
        ad.status = Ad.Status.PAUSED
        ad.deleted_at = timezone.now()
        ad.save(update_fields=["status", "deleted_at", "updated_at"])
        return JsonResponse({"deleted": True})
    data = _payload(request)
    if "link_url" in data and not _url_is_safe(data["link_url"]):
        return JsonResponse({"detail": "Ad link must use http or https."}, status=400)
    allowed = {"title", "link_url", "placement", "target_pincodes", "start_at", "end_at", "advertiser_name", "advertiser_contact"}
    for key in allowed & data.keys():
        setattr(ad, key, data[key])
    image = request.FILES.get("image")
    if image:
        compressed = compress_upload(image, max_dimension=1280)
        if not compressed:
            return JsonResponse({"detail": "Upload a valid image."}, status=400)
        ad.image = compressed
    try:
        ad.full_clean()
    except ValidationError as error:
        return JsonResponse({"detail": error.message_dict if hasattr(error, "message_dict") else error.messages}, status=400)
    ad.save()
    return JsonResponse(_ad_json(ad, request))


@api_view(["POST"])
@permission_classes([IsAdminUser])
@authentication_classes([SessionAuthentication])
def admin_ad_action(request, ad_id, action):
    data = _payload(request)
    with transaction.atomic():
        ad = Ad.objects.select_for_update().filter(pk=ad_id, deleted_at__isnull=True).first()
        if not ad:
            return JsonResponse({"detail": "Ad not found."}, status=404)
        if action == "approve":
            if not ad.image:
                return JsonResponse({"detail": "Upload an ad image before approval."}, status=400)
            try:
                ad.rate_per_view = money(Decimal(str(data["rate_per_view"])))
                ad.rate_per_click = money(Decimal(str(data["rate_per_click"])))
                ad.rate_per_like = money(Decimal(str(data["rate_per_like"])))
                ad.total_budget = money(Decimal(str(data["total_budget"])))
                if data.get("daily_budget_cap") not in (None, ""):
                    ad.daily_budget_cap = money(Decimal(str(data["daily_budget_cap"])))
                if min(ad.rate_per_view, ad.rate_per_click, ad.rate_per_like, ad.total_budget) < 0 or (ad.daily_budget_cap is not None and ad.daily_budget_cap < 0):
                    raise InvalidOperation
            except (KeyError, InvalidOperation, ValueError):
                return JsonResponse({"detail": "Valid rates and total_budget are required."}, status=400)
            ad.status = Ad.Status.ACTIVE if _confirmed(ad) > 0 else Ad.Status.APPROVED
            ad.approved_by = request.user
            ad.approved_at = timezone.now()
            ad.reject_reason = ""
        elif action == "reject":
            reason = str(data.get("reason", "")).strip()
            if not reason:
                return JsonResponse({"detail": "A rejection reason is required."}, status=400)
            ad.status, ad.reject_reason = Ad.Status.REJECTED, reason
        elif action == "pause":
            ad.status = Ad.Status.PAUSED
        elif action == "resume":
            if ad.status != Ad.Status.PAUSED:
                return JsonResponse({"detail": "Only a paused ad can be resumed."}, status=409)
            ad.status = Ad.Status.ACTIVE if ad.approved_at and _confirmed(ad) > 0 else Ad.Status.APPROVED
        else:
            return JsonResponse({"detail": "Unknown action."}, status=404)
        ad.save()
    return JsonResponse(_ad_json(ad, request))


@api_view(["POST"])
@permission_classes([IsAdminUser])
@authentication_classes([SessionAuthentication])
def admin_confirm_payment(request, ad_id):
    data = _payload(request)
    try:
        amount = money(Decimal(str(data["amount"])))
        reference = str(data["reference"]).strip()
        if amount <= 0 or not reference:
            raise InvalidOperation
    except (KeyError, InvalidOperation, ValueError):
        return JsonResponse({"detail": "A positive amount and payment reference are required."}, status=400)
    with transaction.atomic():
        ad = Ad.objects.select_for_update().filter(pk=ad_id, deleted_at__isnull=True).first()
        if not ad:
            return JsonResponse({"detail": "Ad not found."}, status=404)
        try:
            payment = AdPayment.objects.create(ad=ad, amount=money(amount), reference=reference, confirmed_by=request.user)
        except IntegrityError:
            return JsonResponse({"detail": "This payment reference was already recorded for the ad."}, status=409)
        if ad.approved_at and ad.status == Ad.Status.APPROVED:
            ad.status = Ad.Status.ACTIVE
            ad.save(update_fields=["status", "updated_at"])
    return JsonResponse({"id": payment.pk, "amount": str(money(payment.amount)), "reference": payment.reference, "confirmed_at": payment.confirmed_at.isoformat(), "status": ad.status}, status=201)


@api_view(["GET"])
@permission_classes([IsAdminUser])
@authentication_classes([SessionAuthentication])
def admin_dashboard(request):
    ads = Ad.objects.filter(deleted_at__isnull=True).order_by("id")
    if request.GET.get("format") == "csv":
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="ads-report.csv"'
        writer = csv.writer(response)
        writer.writerow(["id", "title", "status", "views", "clicks", "likes", "ctr", "spent", "remaining", "today_spent"])
        for ad in ads:
            stats = _stats(ad)
            writer.writerow([stats[key] for key in ("id", "title", "status", "views", "clicks", "likes", "ctr", "spent", "remaining", "today_spent")])
        return response
    rows = [_stats(ad) for ad in ads]
    return JsonResponse({"ads": rows, "total_earnings": str(money(sum((Decimal(row["spent"]) for row in rows), Decimal("0"))))})


def _stats(ad):
    events = ad.events.all()
    raw = events.values("type").annotate(count=Count("id"))
    counts = {row["type"]: row["count"] for row in raw}
    views, clicks = counts.get("VIEW", 0), counts.get("CLICK", 0)
    spent = _spent(ad)
    now = timezone.now()
    today = _spent(ad, since=timezone.localtime(now).replace(hour=0, minute=0, second=0, microsecond=0))
    pins = events.values("pincode").annotate(
        views=Count("id", filter=Q(type="VIEW")),
        clicks=Count("id", filter=Q(type="CLICK")),
        likes=Count("id", filter=Q(type="LIKE")),
        spent=Sum("amount_charged"),
    ).order_by("pincode")
    pin_rows = list(pins)
    for pin in pin_rows:
        pin["spent"] = money(pin["spent"] or Decimal("0"))
    graph_floor = timezone.localdate() - timedelta(days=6)
    dates = list(events.filter(created_at__date__gte=graph_floor).annotate(
        event_day=TruncDate("created_at", tzinfo=timezone.get_current_timezone())
    ).values("event_day", "type").annotate(count=Count("id")).order_by("event_day"))
    graph_max = max((point["count"] for point in dates), default=0)
    for point in dates:
        point["graph_width"] = round(point["count"] * 100 / graph_max) if graph_max else 0
    return {
        "id": ad.pk, "title": ad.title, "status": ad.status,
        "views": views, "clicks": clicks, "likes": ad.likes.filter(active=True).count(),
        "ctr": round(clicks * 100 / views, 2) if views else 0,
        "spent": str(money(spent)), "remaining": str(money(max(_remaining(ad), Decimal("0")))),
        "today_spent": str(money(today)), "pincode_breakdown": pin_rows, "date_graph": dates,
        "low_budget": _remaining(ad) <= money(max(money(ad.total_budget * Decimal("0.1")), Decimal("1"))),
    }
