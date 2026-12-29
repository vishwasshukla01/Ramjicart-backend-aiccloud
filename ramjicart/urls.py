import mimetypes
import os
import re
from functools import wraps
from django.core.exceptions import ImproperlyConfigured
from django.conf import settings
import ntpath
from pathlib import Path
from urllib.parse import unquote

from django.core.exceptions import SuspiciousFileOperation
from django.core.files.storage import FileSystemStorage
from django.core.files.storage import default_storage
from django.contrib import admin
from django.http import FileResponse, Http404, JsonResponse
from notifications import api as notification_api
from orders import operations
from django.urls import include, path
from django.views.decorators.http import require_safe
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView


def health(_request):
    return JsonResponse({"status": "ok"})


@require_safe
def readiness(request):
    from django.db import DatabaseError
    from orders.models import WebsiteControl
    try:
        ready = WebsiteControl.objects.filter(pk=1).exists()
    except DatabaseError:
        ready = False
    return JsonResponse({"ready": ready}, status=200 if ready else 503, headers={"Cache-Control":"no-store"})


def api_unknown(_request, unmatched):
    return JsonResponse({"detail": "Not found."}, status=404)


def api_not_found(request, exception):
    if request.path.startswith("/api/"):
        return JsonResponse({"detail": "Not found."}, status=404)
    from django.views.defaults import page_not_found

    return page_not_found(request, exception)


@require_safe
def uploaded_media(request, path):
    try:
        normalized_path = path
        for _ in range(16):
            if (
                not normalized_path
                or "\x00" in normalized_path
                or "\\" in normalized_path
                or normalized_path.startswith("/")
                or ntpath.splitdrive(normalized_path)[0]
            ):
                raise Http404
            segments = normalized_path.split("/")
            if any(segment in {"", ".", ".."} for segment in segments):
                raise Http404
            decoded_path = unquote(normalized_path, errors="strict")
            if decoded_path == normalized_path:
                break
            normalized_path = decoded_path
        else:
            raise Http404
    except (UnicodeDecodeError, ValueError):
        raise Http404

    normalized_path = "/".join(segments)
    if not normalized_path.startswith(("food-images/", "restaurant-logos/")):
        raise Http404
    if isinstance(default_storage, FileSystemStorage):
        try:
            storage_root = Path(default_storage.location).resolve()
            resolved_path = Path(default_storage.path(normalized_path)).resolve()
            resolved_path.relative_to(storage_root)
        except (OSError, ValueError, SuspiciousFileOperation):
            raise Http404
    if not default_storage.exists(normalized_path):
        raise Http404
    content_type, _encoding = mimetypes.guess_type(normalized_path)
    response = FileResponse(
        default_storage.open(normalized_path, "rb"),
        content_type=content_type or "application/octet-stream",
    )
    response["Cache-Control"] = "public, max-age=86400"
    return response


def documentation(view):
    if settings.PUBLIC_API_DOCS:
        return view

    protected = admin.site.admin_view(view)

    @wraps(view)
    def private_docs(request, *args, **kwargs):
        # An anonymous redirect would disclose the private admin path.
        if not request.user.is_authenticated or not admin.site.has_permission(request):
            raise Http404
        return protected(request, *args, **kwargs)

    return private_docs


def admin_prefix():
    slug = os.environ.get("RAMJICART_ADMIN_SLUG")
    if slug is None:
        return "admin/"
    if not re.fullmatch(r"[a-z0-9_-]{24,64}", slug):
        raise ImproperlyConfigured("RAMJICART_ADMIN_SLUG must be 24-64 lowercase URL-safe characters.")
    return slug + "/"


prefix = admin_prefix()


urlpatterns = [
    path("api/notifications", notification_api.inbox),
    path("api/notifications/device", notification_api.device),
    path("media/<path:path>", uploaded_media, name="uploaded-media"),
    path(prefix + "company/", admin.site.admin_view(operations.company), name="company"),
    path(prefix + "sales/", admin.site.admin_view(operations.sales), name="sales"),
    path(prefix, admin.site.urls),
    path("api/schema/", documentation(SpectacularAPIView.as_view()), name="schema"),
    path("api/docs/", documentation(SpectacularSwaggerView.as_view(url_name="schema")), name="api-docs"),
    path("api/", include("orders.urls")),
    path("api/<path:unmatched>", api_unknown),
    path("", health, name="health"),
    path("ready/", readiness, name="readiness"),
]

handler404 = "ramjicart.urls.api_not_found"
