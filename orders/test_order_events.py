import asyncio
import json
import time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import AsyncRequestFactory, RequestFactory, TransactionTestCase
from rest_framework_simplejwt.tokens import AccessToken

from .models import AccountProfile, Order, Restaurant
from .streaming import (
    _resolve_restaurant_request,
    _restaurant_order_event_stream,
    restaurant_order_events,
)
from .order_events import ORDER_CHANGE_CHANNEL, publish_restaurant_order_change


class OrderChangeSignalTests(TransactionTestCase):
    def setUp(self):
        self.restaurant = Restaurant.objects.create(
            name="Signal Kitchen",
            email="signal-kitchen@example.test",
            approved=True,
        )

    def make_order(self, gateway_payment_status):
        return Order.objects.create(
            customer_name="Test Customer",
            customer_phone="9000000000",
            restaurant=self.restaurant,
            order_type=Order.OrderType.PICKUP,
            item_total=Decimal("100.00"),
            commission_percentage=Decimal("0.00"),
            commission_amount=Decimal("0.00"),
            customer_total=Decimal("100.00"),
            restaurant_payout=Decimal("100.00"),
            gateway_payment_status=gateway_payment_status,
        )

    @patch("orders.order_events.connections")
    def test_publisher_uses_postgres_notify_with_minimal_order_payload(
        self,
        connection_handler,
    ):
        connection = MagicMock(vendor="postgresql")
        cursor = MagicMock()
        connection.cursor.return_value.__enter__.return_value = cursor
        connection_handler.__getitem__.return_value = connection

        publish_restaurant_order_change(
            self.restaurant.pk,
            "order-id",
            using="default",
        )

        query, parameters = cursor.execute.call_args.args
        self.assertIn("pg_notify", query)
        self.assertEqual(parameters[0], ORDER_CHANGE_CHANNEL)
        self.assertEqual(
            json.loads(parameters[1]),
            {"restaurant_id": self.restaurant.pk, "order_id": "order-id"},
        )

    @patch("orders.order_events.publish_restaurant_order_change")
    def test_cash_order_notification_runs_only_after_commit(self, publish):
        with transaction.atomic():
            order = self.make_order("not_required")
            publish.assert_not_called()

        publish.assert_called_once_with(
            self.restaurant.pk,
            str(order.pk),
            using="default",
        )

    @patch("orders.order_events.publish_restaurant_order_change")
    def test_restaurant_status_change_is_notified_after_commit(self, publish):
        order = self.make_order("not_required")
        publish.reset_mock()

        with transaction.atomic():
            order.status = Order.Status.ACCEPTED
            order.save(update_fields=["status"])
            publish.assert_not_called()

        publish.assert_called_once_with(
            self.restaurant.pk,
            str(order.pk),
            using="default",
        )

    @patch("orders.order_events.publish_restaurant_order_change")
    def test_online_order_is_not_notified_until_payment_is_confirmed(self, publish):
        order = self.make_order("pending")
        publish.assert_not_called()

        with transaction.atomic():
            order.gateway_payment_status = "success"
            order.status = Order.Status.PLACED
            order.save(update_fields=["gateway_payment_status", "status"])
            publish.assert_not_called()

        publish.assert_called_once_with(
            self.restaurant.pk,
            str(order.pk),
            using="default",
        )

    @patch("orders.order_events.publish_restaurant_order_change")
    def test_unconfirmed_online_order_changes_are_not_notified(self, publish):
        order = self.make_order("pending")
        with transaction.atomic():
            order.status = Order.Status.PAYMENT_FAILED
            order.gateway_payment_status = "failed"
            order.save(update_fields=["status", "gateway_payment_status"])

        publish.assert_not_called()


class RestaurantOrderStreamTests(TransactionTestCase):
    def setUp(self):
        user_model = get_user_model()
        self.owner = user_model.objects.create_user(
            username="stream-owner@example.test",
            email="stream-owner@example.test",
            password="SafePassword!2026",
        )
        self.customer = user_model.objects.create_user(
            username="stream-customer@example.test",
            email="stream-customer@example.test",
            password="SafePassword!2026",
        )
        AccountProfile.objects.create(
            user=self.owner,
            role=AccountProfile.Role.RESTAURANT,
            approved=True,
        )
        AccountProfile.objects.create(
            user=self.customer,
            role=AccountProfile.Role.CUSTOMER,
        )
        self.restaurant = Restaurant.objects.create(
            owner=self.owner,
            name="Stream Kitchen",
            email="stream-kitchen@example.test",
            approved=True,
        )
        self.request_factory = AsyncRequestFactory()

    def authorized_request(self, user):
        token = AccessToken.for_user(user)
        return self.request_factory.get(
            "/api/restaurant/orders/events",
            headers={"Authorization": f"Bearer {token}"},
        )

    def test_shared_stream_initial_sync_and_disconnect(self):
        from .streaming import _refresh_frames
        from contextlib import aclosing

        async def run():
            closed = asyncio.Event()
            class Listener:
                async def notifies(self):
                    await asyncio.Event().wait()
                    yield None

                async def close(self):
                    closed.set()

            with patch("orders.streaming._open_postgres_listener", new=AsyncMock(return_value=Listener())), \
                    patch("orders.streaming._subscriptions", return_value=({("customer","test")}, time.time()+60, None)):
                async with aclosing(_refresh_frames(None, "customer", "test", {("customer","test")}, time.time()+60)) as stream:
                    self.assertIn(b"connected", await anext(stream))
                    self.assertIn(b"event: refresh", await asyncio.wait_for(anext(stream), 2))
                await asyncio.wait_for(closed.wait(), 2)

        async_to_sync(run)()

    def test_refresh_permissions_and_isolation(self):
        from .streaming import RefreshHub, refresh_events
        import uuid
        for user, role, status in [(self.owner, "delivery", 403), (self.customer, "restaurant", 403),
                                   (self.customer, "customer", 404)]:
            response = async_to_sync(refresh_events)(self.authorized_request(user), role, uuid.uuid4())
            self.assertEqual(response.status_code, status)
        hub = RefreshHub()
        customer, other, driver = (asyncio.Queue(1) for _ in range(3))
        hub.clients = {customer:{("customer","one")}, other:{("customer","two")}, driver:{("delivery",123)}}
        hub.publish({"order_id":"one"})
        hub.publish({"order_id":"one"})
        self.assertEqual(customer.qsize(), 1)
        self.assertTrue(driver.empty())
        hub.publish({"driver":123})
        self.assertFalse(driver.empty())
        self.assertTrue(other.empty())

    def test_stream_authentication_is_scoped_to_approved_restaurant_owner(self):
        restaurant_id, token_expiration, error = _resolve_restaurant_request(
            self.authorized_request(self.owner)
        )
        self.assertEqual(restaurant_id, self.restaurant.pk)
        self.assertGreater(token_expiration, time.time())
        self.assertIsNone(error)

        restaurant_id, token_expiration, error = _resolve_restaurant_request(
            self.authorized_request(self.customer)
        )
        self.assertIsNone(restaurant_id)
        self.assertIsNone(token_expiration)
        self.assertEqual(error.status_code, 403)

        restaurant_id, token_expiration, error = _resolve_restaurant_request(
            self.request_factory.get("/api/restaurant/orders/events")
        )
        self.assertIsNone(restaurant_id)
        self.assertIsNone(token_expiration)
        self.assertEqual(error.status_code, 401)

    @patch("orders.streaming._open_postgres_listener", new_callable=AsyncMock)
    def test_sync_worker_uses_polling_without_opening_listener(self, listener):
        request = RequestFactory().get("/api/restaurant/orders/events",
            HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(self.owner)}")
        response = async_to_sync(restaurant_order_events)(request)
        self.assertTrue(json.loads(response.content)["pollOnly"])
        listener.assert_not_awaited()

    def test_non_postgres_database_returns_actionable_unavailable_response(self):
        request = self.authorized_request(self.owner)
        response = async_to_sync(restaurant_order_events)(request)

        self.assertEqual(response.status_code, 503)
        self.assertIn(
            "requires PostgreSQL",
            json.loads(response.content)["detail"],
        )

    @patch("orders.streaming._open_postgres_listener", new_callable=AsyncMock)
    def test_owner_receives_an_async_event_stream(self, open_listener):
        connection = _FakeListener(
            [{"restaurant_id": self.restaurant.pk, "order_id": "owned-order"}]
        )
        open_listener.return_value = connection
        response = async_to_sync(restaurant_order_events)(
            self.authorized_request(self.owner)
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/event-stream")

        async def read_frames():
            stream = response.streaming_content
            try:
                return [await stream.__anext__(), await stream.__anext__()]
            finally:
                await stream.aclose()

        frames = async_to_sync(read_frames)()
        open_listener.assert_awaited_once()
        self.assertEqual(frames[0], b": connected\n\n")
        self.assertIn(b'"orderId":"owned-order"', frames[1])
        self.assertTrue(connection.closed)

    def test_event_stream_forwards_only_the_owning_restaurants_changes(self):
        connection = _FakeListener(
            [
                {"restaurant_id": self.restaurant.pk + 1, "order_id": "other-order"},
                {"restaurant_id": self.restaurant.pk, "order_id": "owned-order"},
            ]
        )
        stream = _restaurant_order_event_stream(
            connection,
            self.restaurant.pk,
            time.time() + 60,
            self.authorized_request(self.owner),
        )

        async def read_frames():
            try:
                with patch(
                    "orders.streaming._has_restaurant_stream_access",
                    new=AsyncMock(return_value=True),
                ):
                    return [await stream.__anext__(), await stream.__anext__()]
            finally:
                await stream.aclose()

        frames = async_to_sync(read_frames)()

        self.assertEqual(frames[0], b": connected\n\n")
        self.assertIn(b"event: orders_changed", frames[1])
        self.assertIn(b'"orderId":"owned-order"', frames[1])
        self.assertNotIn(b"other-order", frames[1])
        self.assertTrue(connection.closed)


class _FakeListener:
    def __init__(self, events):
        self.events = list(events)
        self.closed = False

    async def notifies(self, timeout=None, stop_after=None):
        for event in self.events:
            yield SimpleNamespace(payload=json.dumps(event))
        self.events.clear()
        await asyncio.Event().wait()

    async def close(self):
        self.closed = True
