import json
from urllib.parse import urlencode
from urllib.request import urlopen

from django.conf import settings
from django.http import JsonResponse


ACTIONS = {
    "/api/auth/login": "login",
    "/api/auth/register": "register",
    "/api/auth/whatsapp/send": "otp",
    "/api/customer/orders": "checkout",
}


def public_settings():
    if settings.TURNSTILE_ENABLED:
        return {"siteKey": settings.TURNSTILE_SITE_KEY, "actions": ACTIONS}
    return None


def check_request(request):
    if not settings.TURNSTILE_ENABLED or request.method != "POST":
        return None
    action = ACTIONS.get(request.path.rstrip("/"))
    if not action:
        return None
    token = request.headers.get("X-Turnstile-Token", "").strip()
    error = {"detail": "Verification failed. Please refresh and try again."}
    if not token or len(token) > 2048:
        return JsonResponse(error, status=403)
    payload = urlencode({"secret": settings.TURNSTILE_SECRET_KEY, "response": token}).encode()
    try:
        with urlopen("https://challenges.cloudflare.com/turnstile/v0/siteverify",
                     data=payload, timeout=4) as response:
            result = json.load(response)
    except (OSError, ValueError, TimeoutError):
        return JsonResponse(error, status=503)
    if not (isinstance(result, dict) and result.get("success") is True
            and result.get("action") == action
            and result.get("hostname") in settings.TURNSTILE_HOSTS):
        return JsonResponse(error, status=403)
    return None
