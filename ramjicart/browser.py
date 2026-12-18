"""Browser clients use host-only cookies. Native clients retain bearer authentication."""
import logging

from django.conf import settings
from django.http import JsonResponse
from django.utils.cache import patch_vary_headers

logger = logging.getLogger("ramjicart.security")
ACCESS = "rc_access"
REFRESH = "rc_refresh"
AUTH = "/api/auth/"
ISSUE = {AUTH + "login", AUTH + "register", AUTH + "refresh"}


def browser_tokens(request, payload, status=200):
    if not getattr(request, "browser_session", False):
        return JsonResponse(payload, status=status)
    access = payload.pop("accessToken")
    refresh = payload.pop("refreshToken")
    payload.pop("tokenType", None)
    payload["authenticated"] = True
    response = JsonResponse(payload, status=status)
    for name, value, path, lifetime in (
        (ACCESS, access, "/api/", "ACCESS_TOKEN_LIFETIME"),
        (REFRESH, refresh, AUTH, "REFRESH_TOKEN_LIFETIME"),
    ):
        response.set_cookie(
            name, value, path=path, httponly=True, secure=settings.SESSION_COOKIE_SECURE,
            samesite="Strict", max_age=int(settings.SIMPLE_JWT[lifetime].total_seconds()),
        )
    return response


def browser_sessions(get_response):
    def middleware(request):
        path = request.path_info
        if not path.startswith("/api/"):
            return get_response(request)
        # Only opt in via a non-simple header. A cross-origin form cannot set it.
        mode = request.headers.get("X-Requested-With")
        request.browser_session = mode == "Ramjicart"
        if request.browser_session:
            origin = request.headers.get("Origin")
            same = request.build_absolute_uri("/").rstrip("/")
            if (origin and origin != same and origin not in settings.CORS_ALLOWED_ORIGINS) or (
                not origin and request.method not in ("GET", "HEAD", "OPTIONS")
            ):
                return JsonResponse({"detail": "Untrusted browser origin."}, status=403)
            if path not in ISSUE and ACCESS in request.COOKIES:
                request.META["HTTP_AUTHORIZATION"] = "Bearer " + request.COOKIES[ACCESS]
        response = get_response(request)
        if request.browser_session and path == AUTH + "logout" and response.status_code == 200:
            response.delete_cookie(ACCESS, path="/api/", samesite="Strict")
            response.delete_cookie(REFRESH, path=AUTH, samesite="Strict")
        if request.browser_session or path.startswith(AUTH) or request.headers.get("Authorization"):
            response["Cache-Control"] = "private, no-store"
            patch_vary_headers(response, ("Cookie", "Authorization", "X-Requested-With"))
        if response.status_code == 429 or (response.status_code == 403 and request.method != "GET"):
            match = request.resolver_match
            logger.warning("API security event status=%s route=%s", response.status_code,
                           match.route if match else "unknown")
        return response
    return middleware
