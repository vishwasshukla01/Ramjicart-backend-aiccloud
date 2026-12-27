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
        connect_timeout=8,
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

    # A synchronous WSGI worker cannot serve an unbounded async iterator.
    if "wsgi.version" in request.META:
        return JsonResponse({"pollOnly": True}, headers={"Cache-Control": "no-store"})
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


# One PostgreSQL listener per ASGI loop for customer and partner refresh hints.
# The browser never receives a database payload or other customers' identifiers.
import asyncio


class RefreshHub:
    def __init__(self):
        self.clients = {}
        self.task = None

    def publish(self, event):
        topics = {("customer", event.get("order_id")), ("restaurant", event.get("restaurant_id"))}
        if event.get("dispatch"):
            topics.add(("delivery", "offers"))
        if event.get("driver"):
            topics.add(("delivery", event["driver"]))
        for queue, subscriptions in tuple(self.clients.items()):
            if not topics.isdisjoint(subscriptions) and queue.empty():
                queue.put_nowait(True)

    async def listen(self):
        try:
            connection = await _open_postgres_listener()
            try:
                # Refresh after LISTEN is active to close the initial snapshot race.
                for queue in self.clients:
                    if queue.empty():
                        queue.put_nowait(True)
                async for message in connection.notifies():
                    self.publish(json.loads(message.payload))
            finally:
                await connection.close()
        except Exception:
            logger.exception("Order listener interrupted")
        finally:
            for queue in self.clients:
                if not queue.empty():
                    queue.get_nowait()
                queue.put_nowait(False)


def _subscriptions(request, role, order_id):
    # ASGI responses may be open for minutes. Release the short-lived ORM
    # connection after checking permissions instead of tying it to the stream.
    from django.db import connection
    try:
        return _stream_topics(request, role, order_id)
    finally:
        if connection.vendor == "postgresql" and not connection.in_atomic_block:
            connection.close()


def _stream_topics(request, role, order_id):
    try:
        auth = JWTAuthentication().authenticate(request)
    except AuthenticationFailed:
        auth = None
    if not auth:
        return None, 0, JsonResponse({"detail": "Login required."}, status=401)
    request.user = auth[0]
    if role == "customer":
        error = views._require_role(request, views.AccountProfile.Role.CUSTOMER)
        if not error and not views.Order.objects.filter(pk=order_id, customer=request.user).exists():
            error = JsonResponse({"detail": "Order unavailable."}, status=404)
        topics = {("customer", str(order_id))}
    elif role == "restaurant":
        shop, error = views._restaurant_for_request(request)
        topics = {("restaurant", shop.pk)} if shop else set()
    else:
        profile, error = views._delivery_partner_profile(request)
        topics = {("delivery", "offers"), ("delivery", profile.pk)} if profile else set()
    return topics, int(auth[1]["exp"]), error


async def _refresh_frames(request, role, order_id, topics, expiry):
    loop = asyncio.get_running_loop()
    hub = getattr(loop, "_ramjicart_refresh", None)
    if hub is None or hub.task.done():
        hub = RefreshHub()
        loop._ramjicart_refresh = hub
        hub.task = loop.create_task(hub.listen())
    queue = asyncio.Queue(maxsize=1)
    hub.clients[queue] = topics
    try:
        yield b": connected\n\n"
        while time.time() < expiry:
            try:
                changed = await asyncio.wait_for(queue.get(), min(HEARTBEAT_SECONDS, expiry-time.time()))
            except asyncio.TimeoutError:
                yield b": keepalive\n\n"
                continue
            if not changed or time.time() >= expiry:
                break
            access, _, error = await sync_to_async(_subscriptions)(request, role, order_id)
            if error or access != topics:
                break
            yield b"event: refresh\ndata: {}\n\n"
    finally:
        hub.clients.pop(queue, None)
        if not hub.clients and getattr(loop, "_ramjicart_refresh", None) is hub:
            del loop._ramjicart_refresh
            hub.task.cancel()


async def refresh_events(request, role, order_id=None):
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    topics, expiry, error = await sync_to_async(_subscriptions)(request, role, order_id)
    if error:
        return error
    if "wsgi.version" in request.META or not POSTGRES_ERRORS:
        return JsonResponse({"pollOnly": True}, headers={"Cache-Control": "no-store"})
    return StreamingHttpResponse(
        _refresh_frames(request, role, order_id, topics, expiry),
        content_type="text/event-stream",
        headers={"Cache-Control": "private, no-store, no-transform", "X-Accel-Buffering": "no", "Vary": "Authorization"},
    )
