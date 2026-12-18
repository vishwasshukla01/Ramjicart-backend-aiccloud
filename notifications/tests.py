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
