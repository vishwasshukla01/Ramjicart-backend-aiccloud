from datetime import timedelta
from uuid import UUID

from django.conf import settings
from django.core.cache import cache
from django.db.models import F
from django.utils import timezone
from rest_framework.decorators import api_view, authentication_classes, permission_classes, throttle_classes
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle

from .models import SiteVisit


class TrafficThrottle(AnonRateThrottle):
    rate = "90/minute"
    scope = "site_traffic"


@api_view(["POST"])
@authentication_classes([])
@permission_classes([])
@throttle_classes([TrafficThrottle])
def visit(request):
    if request.headers.get("Origin") not in settings.CORS_ALLOWED_ORIGINS:
        return Response(status=403)
    # Tiny text/plain messages avoid a CORS preflight for each page.
    if request.content_type != "text/plain" or len(request.body) != 38:
        return Response(status=400)
    try:
        event, value = request.body.decode("ascii").split(":")
        browser = UUID(value)
        if event not in ("v", "h") or browser.version != 4:
            raise ValueError
    except ValueError:
        return Response(status=400)
    now = timezone.now()
    day = timezone.localdate(now)
    rows = SiteVisit.objects.filter(day=day, browser=browser)
    if event == "h":
        rows.filter(last_seen__lt=now - timedelta(seconds=90)).update(last_seen=now)
    else:
        SiteVisit.objects.update_or_create(
            day=day, browser=browser,
            defaults={"last_seen": now, "views": F("views") + 1},
            create_defaults={"last_seen": now, "views": 1},
        )
        if cache.add("traffic-clean-" + day.isoformat(), True, 86400):
            SiteVisit.objects.filter(day__lt=day - timedelta(days=6)).delete()
    return Response(status=204)
