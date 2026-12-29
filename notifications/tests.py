from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from orders.models import AccountProfile, Order, Restaurant
from .events import record
from .jobs import nearby_orders, campaigns
from .models import Notice, Device, Delivery, Campaign
from .push import send_pending


class NotificationTests(TestCase):
    def setUp(self):
        def user(name, role):
            account = get_user_model().objects.create_user(username=name)
            AccountProfile.objects.create(user=account, role=role)
            return account
        self.customer = user("buyer", "customer")
        self.owner = user("shop", "restaurant")
        self.driver = user("driver", "delivery_partner")
        self.shop = Restaurant.objects.create(
            owner=self.owner, name="Sample", email="demo@example.test", approved=True,
            latitude=26, longitude=82,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.customer)

    def order(self, **fields):
        return Order.objects.create(
            restaurant=self.shop, customer=self.customer, customer_name="Example", customer_phone="0000",
            order_type="delivery", item_total=90, customer_total=100, restaurant_payout=80,
            commission_percentage=10, commission_amount=10, confirmation_code="9988", **fields,
        )

    def test_phone_alerts_show_status_without_private_details(self):
        from .push import push_data

        order = self.order(status="placed", gateway_payment_status="success")
        def body(user, kind):
            notice = Notice.objects.get(order=order, recipient=user, kind=kind)
            return push_data(notice)["statusText"]

        self.assertEqual(body(self.owner, "placed"), "New order received")
        self.assertEqual(body(self.customer, "placed"), "Order placed")
        for status, text in (
            (Order.Status.ACCEPTED, "Order accepted by the restaurant"),
            (Order.Status.PREPARING, "Your order is being prepared"),
            (Order.Status.READY_FOR_PICKUP, "Your order is ready for the delivery partner"),
            (Order.Status.OUT_FOR_DELIVERY, "Your order is on the way"),
            (Order.Status.COMPLETED, "Order completed"),
        ):
            order.status = status
            order.save(update_fields=["status"])
            self.assertEqual(body(self.customer, status), text)
        private = record(self.customer.pk, "other", "offer", "Private details")
        self.assertNotIn("statusText", push_data(private))

    def test_payment_gate_and_retries(self):
        order = self.order(status="payment_pending", gateway_payment_status="pending")
        self.assertFalse(Notice.objects.exists())
        order.status = "placed"
        order.gateway_payment_status = "success"
        for _ in range(2):
            order.save(update_fields=["status", "gateway_payment_status"])
        self.assertEqual(Notice.objects.count(), 2)
        order.refund_status = "pending"
        for _ in range(2):
            order.save(update_fields=["refund_status"])
        self.assertEqual(Notice.objects.filter(kind="refund_pending").count(), 1)

    def test_no_notice_after_rollback(self):
        with transaction.atomic():
            self.order()
            transaction.set_rollback(True)
        self.assertFalse(Notice.objects.exists())

    def test_read_is_per_recipient(self):
        self.order()
        response = self.client.get("/api/notifications")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "9988")
        self.assertEqual(response.json()["unread"], 1)
        self.client.post("/api/notifications", {"action": "read", "through": 999}, format="json")
        self.assertEqual(self.client.get("/api/notifications").json()["unread"], 0)
        self.assertEqual(Notice.objects.filter(recipient=self.owner, read_at=None).count(), 1)
        self.assertIn(APIClient().get("/api/notifications").status_code, (401, 403))

    def test_summary_and_read_cursor(self):
        initial = record(self.customer.pk, "one", "test", "First")
        record(self.customer.pk, "two", "test", "Later")
        self.client.post("/api/notifications", {"action":"read", "through":initial.pk}, format="json")
        self.assertEqual(self.client.get("/api/notifications?summary=1").json(), {"unread":1})

    def test_stock_alert_only_on_threshold_crossing(self):
        from orders.inventory import deduct_locked_stock
        from orders.models import Category, Food
        food = Food.objects.create(restaurant=self.shop, category=Category.objects.create(name="Meals"),
                                   price=10, name="Meal", stock_quantity=3)
        order = self.order()
        for _ in range(2):
            deduct_locked_stock(order, {food.pk:food}, {food.pk:1})
        self.assertEqual(Notice.objects.filter(kind="stock", recipient=self.owner).count(), 1)

    def test_driver_offer_requires_recent_location(self):
        self.order(status="ready_for_pickup")
        now = timezone.now()
        driver = AccountProfile.objects.filter(user=self.driver)
        driver.update(latitude=26, longitude=82, location_updated_at=now-timedelta(hours=1))
        nearby_orders(now)
        self.assertFalse(Notice.objects.filter(recipient=self.driver).exists())
        driver.update(location_updated_at=now)
        nearby_orders(now)
        nearby_orders(now)
        self.assertEqual(Notice.objects.filter(recipient=self.driver).count(), 1)

    def test_weekly_offers_and_unique_click(self):
        from .push import push_data
        url = "/api/notifications"
        post = lambda **data: self.client.post(url, data, format="json")
        self.assertEqual(post(action="offers", city="Gaur", pin="12").status_code, 400)
        post(action="offers", city="Gaur", pin="272163")
        now = timezone.now()
        for pin in ["272163", "222222"]:
            Campaign.objects.create(pin=pin, title="Lunch", message="Menu", scheduled=now,
                                    link="/menu", enabled=True, weekly=True)
        campaigns(now)
        campaigns(now)
        first = Notice.objects.get()
        self.assertEqual(push_data(first)["offerTitle"], "Lunch")
        for _ in range(2):
            self.assertEqual(post(action="click", id=first.pk).json()["link"], "/menu")
        self.assertEqual(Notice.objects.filter(clicked__isnull=False).count(), 1)
        campaigns(now+timedelta(days=7))
        self.assertEqual(Notice.objects.count(), 2)
        post(action="offers", city="")
        campaigns(now+timedelta(days=14))
        self.assertEqual(Notice.objects.count(), 2)

    @override_settings(NOTIFICATIONS_PUSH_ENABLED=True)
    @patch("notifications.push.firebase_app")
    @patch("firebase_admin.messaging.send")
    def test_unsubscribe_stops_queued_push(self, send, app):
        url = "/api/notifications"
        self.client.post(url, {"action":"offers", "city":"Gaur"}, format="json")
        Device.objects.create(user=self.customer, fingerprint="fake", token="fake")
        Campaign.objects.create(message="Sale", enabled=True)
        campaigns(timezone.now())
        self.assertEqual(Delivery.objects.count(), 1)
        self.client.post(url, {"action":"offers", "city":""}, format="json")
        send_pending(timezone.now())
        send.assert_not_called()
        self.assertFalse(Delivery.objects.exists())

    def test_inactive_buyer_filter(self):
        self.client.post("/api/notifications", {"action":"offers", "city":"Gaur"}, format="json")
        order = self.order(status=Order.Status.COMPLETED)
        for age in [1, 20]:
            Order.objects.filter(pk=order.pk).update(created_at=timezone.now()-timedelta(days=age))
            Campaign.objects.create(message=str(age), enabled=True, inactive_days=14)
            campaigns(timezone.now())
        self.assertEqual(Notice.objects.get(kind="offer").message, "20")

    def test_campaign_is_opt_in_and_city_scoped(self):
        Campaign.objects.create(city="Basti", message="Offer A", enabled=True)
        campaigns(timezone.now())
        self.assertFalse(Notice.objects.exists())
        self.client.post("/api/notifications", {"action": "offers", "city": " BASTI "}, format="json")
        for city in ["Lucknow", "Basti"]:
            Campaign.objects.create(city=city, message=city, enabled=True)
        campaigns(timezone.now())
        campaigns(timezone.now())
        self.assertEqual(Notice.objects.get().message, "Basti")

    @override_settings(NOTIFICATIONS_PUSH_ENABLED=True)
    def test_device_ownership_and_detach(self):
        payload = {"action": "enable", "token": "example-local-only-device-token"}
        url = "/api/notifications/device"
        self.assertEqual(self.client.post(url, payload, format="json").status_code, 200)
        self.order()
        self.assertEqual(Delivery.objects.count(), 1)
        self.client.force_authenticate(user=self.driver)
        self.client.post(url, payload, format="json")
        self.assertFalse(Delivery.objects.exists())
        self.client.post(url, {**payload, "action": "remove"}, format="json")
        self.assertFalse(Device.objects.exists())

    @override_settings(NOTIFICATIONS_PUSH_ENABLED=True)
    @patch("notifications.push.firebase_app")
    @patch("firebase_admin.messaging.send")
    def test_push_retries_and_excludes_order_data(self, send, app):
        Device.objects.create(user=self.customer, token="fake", fingerprint="local")
        record(self.customer.pk, "abc", "test", "private test")
        send.side_effect = [RuntimeError("offline"), "ok"]
        send_pending(timezone.now())
        self.assertEqual(Delivery.objects.get().attempts, 1)
        send_pending(timezone.now()+timedelta(minutes=3))
        self.assertFalse(Delivery.objects.exists())
        self.assertNotIn("private test", str(send.call_args.args[0].data))


    @override_settings(NOTIFICATIONS_PUSH_ENABLED=True)
    @patch("notifications.events.wake_after_commit")
    def test_push_wakes_only_for_new_order_delivery(self, wake):
        order = self.order()
        wake.reset_mock()
        Device.objects.create(user=self.customer, fingerprint="wake", token="example")
        for _ in range(2):
            record(self.customer.pk, "new-status", "accepted", "Accepted", order)
        record(self.customer.pk, "campaign-only", "offer", "Offer")
        wake.assert_called_once_with()

    @patch("notifications.events.wake_after_commit")
    def test_ready_dispatch_without_customer_device(self, wake):
        order = self.order(status=Order.Status.READY_FOR_PICKUP, gateway_payment_status="not_required")
        wake.assert_any_call(dispatch=True)

    @patch("notifications.wake._publish")
    def test_wake_commit_and_rollback(self, publish):
        from .wake import wake_after_commit
        with patch("notifications.wake.connection") as db:
            db.vendor = "postgresql"
            with self.captureOnCommitCallbacks(execute=True):
                with transaction.atomic():
                    wake_after_commit(True)
                    transaction.set_rollback(True)
                wake_after_commit()
                publish.assert_not_called()
            publish.assert_called_once_with(False)

    @override_settings(NOTIFICATIONS_PUSH_ENABLED=True)
    @patch("notifications.push.firebase_app")
    @patch("firebase_admin.messaging.send")
    def test_fast_lane_skips_offers_and_sweep_does_not_resend(self, send, app):
        from .wake import flush_orders
        order = self.order()
        Device.objects.create(user=self.customer, fingerprint="fast", token="fake")
        record(self.customer.pk, "offer-only", "offer", "Offer")
        record(self.customer.pk, "order-only", "accepted", "Accepted", order)
        flush_orders(False)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(Delivery.objects.get().notice.kind, "offer")
        send_pending(timezone.now())
        self.assertEqual(send.call_count, 2)

    @override_settings(NOTIFICATIONS_PUSH_ENABLED=False)
    def test_worker_single_pass(self):
        from django.core.management import call_command
        call_command("process_notifications")

    def test_listener_drains_on_order_and_dispatch(self):
        import sys
        from types import SimpleNamespace
        from unittest.mock import Mock, call
        from threading import Event
        from .wake import listen, CHANNEL
        stop = Event()
        def events():
            yield SimpleNamespace(payload="order")
            yield SimpleNamespace(payload="dispatch")
            stop.set()
        driver = Mock()
        from contextlib import nullcontext
        raw = Mock()
        raw.notifies.return_value = events()
        driver.connect.return_value = nullcontext(raw)
        with patch("orders.streaming._postgres_connection_info", return_value=""), \
                patch.dict(sys.modules, {"psycopg": driver}), \
                patch("notifications.wake.flush_orders") as flush:
            listen(stop)
        raw.execute.assert_called_once_with("LISTEN " + CHANNEL)
        self.assertEqual(flush.call_args_list, [call(True), call(False), call(True)])
