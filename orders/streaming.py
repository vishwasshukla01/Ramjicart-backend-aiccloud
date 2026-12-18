import json
import logging
import time

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.http import (
    HttpResponseNotAllowed,
    JsonResponse,
    StreamingHttpResponse,
)
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.authentication import JWTAuthentication

from . import views
from .order_events import ORDER_CHANGE_CHANNEL

# SQLite development and tests do not need the native PostgreSQL driver.
if "postgresql" in settings.DATABASES["default"]["ENGINE"]:
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo
    POSTGRES_ERRORS = (psycopg.Error,)
else:
    POSTGRES_ERRORS = ()

logger = logging.getLogger(__name__)
HEARTBEAT_SECONDS = 15


def _postgres_connection_info():
    database = settings.DATABASES["default"]
    if "postgresql" not in database["ENGINE"]:
        raise ImproperlyConfigured(
            "Restaurant order SSE requires PostgreSQL with LISTEN/NOTIFY support."
        )

    parameters = {}
    for django_name, postgres_name in (
        ("NAME", "dbname"),
        ("USER", "user"),
        ("PASSWORD", "password"),
        ("HOST", "host"),
        ("PORT", "port"),
    ):
        value = database.get(django_name)
        if value not in (None, ""):
            parameters[postgres_name] = value
    parameters.update(database.get("OPTIONS", {}))
    parameters.setdefault("application_name", "ramjicart-restaurant-order-sse")
    return make_conninfo(**parameters)


def _resolve_restaurant_request(request):
    try:
        authentication = JWTAuthentication().authenticate(request)
    except AuthenticationFailed:
        authentication = None

    if authentication is None:
        return None, None, JsonResponse(
            {"detail": "Please log in with a valid access token."}, status=401
        )

    request.user = authentication[0]
    restaurant, error = views._restaurant_for_request(request)
    if error:
        return None, None, error
    return restaurant.pk, int(authentication[1]["exp"]), None


async def _has_restaurant_stream_access(request, restaurant_id):
    current_restaurant_id, _token_expiration, error = await sync_to_async(
        _resolve_restaurant_request,
        thread_sensitive=True,
    )(request)
    return error is None and current_restaurant_id == restaurant_id


async def _open_postgres_listener():
    conninfo = _postgres_connection_info()
    connection = await psycopg.AsyncConnection.connect(
        conninfo,
        autocommit=True,
    )
    try:
        await connection.execute(
            sql.SQL("LISTEN {}").format(sql.Identifier(ORDER_CHANGE_CHANNEL))
        )
    except POSTGRES_ERRORS:
        await connection.close()
        raise
    return connection


async def _restaurant_order_event_stream(
    connection,
    restaurant_id,
    token_expiration,
    request,
):
    try:
        yield b": connected\n\n"
        while True:
            remaining_token_lifetime = token_expiration - time.time()
            if remaining_token_lifetime <= 0:
                return
            sent_event = False
            async for notification in connection.notifies(
                timeout=min(HEARTBEAT_SECONDS, remaining_token_lifetime),
                stop_after=1,
            ):
                event = json.loads(notification.payload)
                if event.get("restaurant_id") != restaurant_id:
                    continue
                if time.time() >= token_expiration:
                    return
                if not await _has_restaurant_stream_access(request, restaurant_id):
                    return
                if time.time() >= token_expiration:
                    return
                data = json.dumps(
                    {"orderId": event["order_id"]},
                    separators=(",", ":"),
                )
                yield f"event: orders_changed\ndata: {data}\n\n".encode("utf-8")
                sent_event = True
            if not sent_event:
                if time.time() >= token_expiration:
                    return
                yield b": keepalive\n\n"
    except POSTGRES_ERRORS:
        logger.exception("Restaurant order event listener failed.")
        raise
    finally:
        await connection.close()


async def restaurant_order_events(request):
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])

    restaurant_id, token_expiration, error = await sync_to_async(
        _resolve_restaurant_request,
        thread_sensitive=True,
    )(request)
    if error:
        return error

    try:
        connection = await _open_postgres_listener()
    except ImproperlyConfigured as error:
        return JsonResponse({"detail": str(error)}, status=503)
    except POSTGRES_ERRORS:
        logger.exception("Could not establish the restaurant order event listener.")
        return JsonResponse(
            {"detail": "PostgreSQL order events are temporarily unavailable."},
            status=503,
        )

    response = StreamingHttpResponse(
        _restaurant_order_event_stream(
            connection,
            restaurant_id,
            token_expiration,
            request,
        ),
        content_type="text/event-stream",
    )
    response["Cache-Control"] = "no-cache, no-store, no-transform"
    response["X-Accel-Buffering"] = "no"
    response["Vary"] = "Authorization"
    return response
