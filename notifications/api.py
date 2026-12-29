import hashlib
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from drf_spectacular.utils import extend_schema
from drf_spectacular.types import OpenApiTypes

from .models import Notice, Preference, Device
from .devices import detach


def response(data, status=200):
    return Response(data, status=status, headers={"Cache-Control": "private, no-store"})


@extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def inbox(request):
    profile = getattr(request.user, "account_profile", None)
    if profile and not profile.approved:
        return response({"detail": "Account not approved."}, 403)
    customer = bool(profile and profile.role == "customer")
    own = Notice.objects.filter(recipient=request.user)
    if request.method == "POST":
        data = request.data
        if not isinstance(data, dict):
            return response({"detail": "Expected an object."}, 400)
        if data.get("action") == "read":
            through = data.get("through")
            if type(through) is not int or not 0 < through < 2**63:
                return response({"detail": "Invalid notice."}, 400)
            own.filter(pk__lte=through, read_at=None).update(read_at=timezone.now())
        elif data.get("action") == "click" and customer:
            pk = data.get("id")
            if type(pk) is not int or not 0 < pk < 2**63:
                return response({"detail": "Invalid offer."}, 400)
            offer = own.filter(pk=pk, kind="offer", campaign__isnull=False)
            link = offer.values_list("campaign__link", flat=True).first()
            if not link:
                return response({"detail": "Offer unavailable."}, 404)
            offer.filter(clicked=None).update(clicked=timezone.now(), read_at=timezone.now())
            return response({"link": link})
        elif data.get("action") == "offers" and customer:
            city = data.get("city")
            if not isinstance(city, str) or len(city) > 100:
                return response({"detail": "Invalid city."}, 400)
            import re
            pin = data.get("pin", "")
            if not isinstance(pin, str) or (pin and not re.fullmatch(r"[1-9][0-9]{5}", pin)):
                return response({"detail": "Invalid PIN."}, 400)
            Preference.objects.update_or_create(user=request.user, defaults={
                "offer_city": city.strip().lower(), "offer_pin": pin if city.strip() else ""})
        else:
            return response({"detail": "Unknown action."}, 400)
    if request.method == "GET" and request.query_params.get("summary") == "1":
        return response({"unread": own.filter(read_at=None).count()})
    before = request.query_params.get("before")
    rows = own.order_by("-id")
    if before:
        if not before.isascii() or not before.isdigit() or len(before) > 18:
            return response({"detail": "Invalid cursor."}, 400)
        rows = rows.filter(pk__lt=int(before))
    items = list(rows.values("id", "message", "kind", "created", "read_at", "campaign__title", "campaign__image")[:31])
    return response({
        "items": items[:30], "more": len(items) > 30, "unread": own.filter(read_at=None).count(),
        "city": Preference.objects.filter(user=request.user).values_list("offer_city", flat=True).first() or "",
        "pin": Preference.objects.filter(user=request.user).values_list("offer_pin", flat=True).first() or "",
        "canSubscribe": customer,
        "push": settings.NOTIFICATIONS_PUSH_ENABLED,
    })


@extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
@transaction.atomic
def device(request):
    data = request.data
    token = data.get("token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not 20 <= len(token) <= 4096:
        return response({"detail": "Invalid device registration."}, 400)
    fingerprint = hashlib.sha256(token.encode()).hexdigest()
    if data.get("action") == "remove":
        detach(request.user, token)
    elif data.get("action") == "enable" and settings.NOTIFICATIONS_PUSH_ENABLED:
        device, _ = Device.objects.update_or_create(
            fingerprint=fingerprint, defaults={"user": request.user, "token": token}
        )
        device.delivery_set.exclude(notice__recipient=request.user).delete()
    else:
        return response({"detail": "Push is unavailable."}, 400)
    return response({"ok": True})
