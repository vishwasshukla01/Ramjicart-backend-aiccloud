from datetime import datetime, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from .models import AccountProfile, DailyAccess, DailyReceipt, DailySubscription, Food, Restaurant


@override_settings(CASHFREE_ENABLED=True, CASHFREE_ENVIRONMENT="sandbox")
class DailyTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.buyer = self.account("buyer", "customer")
        self.seller = self.account("seller", "restaurant")
        self.shop = Restaurant.objects.create(owner=self.seller, approved=True, name="Milk", email="milk@example.org")
        self.food = Food.objects.create(restaurant=self.shop, name="Breakfast", available=True,
                                        price=55, stock_quantity=10)
        self.access = DailyAccess.objects.create(restaurant=self.shop, pincodes="272001", enabled=True)
        self.now = timezone.make_aware(datetime(2027, 1, 1, 7))
        clock = patch("orders.daily.timezone.localtime", return_value=self.now)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.publish = dict(action="publish", food=self.food.id, fee="5", slots=["morning"])
        self.tomorrow = str(self.now.date() + timedelta(days=1))

    def account(self, name, role):
        user = get_user_model().objects.create_user(username=name)
        AccountProfile.objects.update_or_create(user=user, defaults=dict(role=role, approved=True))
        return user

    def call(self, seller=False, body=None, status=200, user=None):
        self.client.force_authenticate(user or (self.seller if seller else self.buyer))
        url = "/api/" + ("restaurant" if seller else "customer") + "/daily"
        response = self.client.post(url, body, format="json") if body else self.client.get(url + "?pin=272001")
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def start(self, pending=False):
        self.call(True, self.publish)
        plan = self.call()["plans"][0]
        body = dict(action="subscribe", plan=plan["plan"], slot="morning", days=7,
                    address="12 Test Lane", phone="9123456789", pin="272001",
                    terms=True, advance="42.00", price=plan["price"], fee=plan["fee"], title=plan["name"], start=self.tomorrow)
        self.call(False, dict(body, price="1"), 400)
        self.call(False, dict(body, pin="272002"), 400)
        self.call(False, dict(body, terms=False), 400)
        self.call(False, dict(body, advance="0.01"), 400)
        def create(method, path, payload):
            self.assertEqual(payload["order_amount"], 42)
            return {"order_id": payload["order_id"], "payment_session_id": "demo", "order_status": "ACTIVE"}
        with patch("orders.views._cashfree_api", side_effect=create):
            self.assertEqual(self.call(False, body)["paymentSessionId"], "demo")
        self.call(False, body, 409)
        sub = DailySubscription.objects.get()
        self.assertEqual(self.call(True)["subscriptions"], [])
        if pending:
            return sub
        from .daily_payments import record
        payment = dict(payment_status="SUCCESS", cf_payment_id="111", payment_currency="INR", payment_amount=42)
        self.assertFalse(record(sub.gateway_id, dict(payment, payment_amount=1)))
        self.assertTrue(record(sub.gateway_id, payment))
        self.assertTrue(record(sub.gateway_id, payment))
        self.assertEqual(sub.dailypayment_set.count(), 1)
        self.assertEqual(self.call()["subscriptions"][0]["total"], "54.00")
        return self.call()["subscriptions"][0]

    def change(self, action, seller=False, status=200, **fields):
        row = self.call(seller)["subscriptions"][0]
        self.call(seller, dict(action=action, id=row["id"], revision=row["revision"], day=row["day"], **fields), status)

    def test_permission(self):
        self.access.enabled = False
        self.access.save()
        self.call(True, self.publish, 403)
        self.call(True, self.publish, 403, self.buyer)
        self.assertEqual(self.call()["plans"], [])

    def test_pause_skip_ownership(self):
        row = self.start()
        self.call(False, dict(action="cancel", id=row["id"], revision=0), 404,
                  self.account("other", "customer"))
        self.client.force_authenticate(self.seller)
        url = f"/api/restaurant/products/{self.food.pk}"
        self.assertEqual(self.client.delete(url).status_code, 409)
        self.change("pause", until="2027-01-07")
        self.assertEqual(self.call()["subscriptions"][0]["day"], "2027-01-07")
        self.change("resume")
        self.change("skip")
        self.call(False, dict(action="skip", id=row["id"], revision=0), 400)
        self.assertEqual(self.call()["subscriptions"][0]["day"], "2027-01-03")
        self.change("cancel")
        self.assertEqual(self.call()["subscriptions"], [])

    def test_delivery(self):
        self.start()
        self.change("extra", food=self.food.id, qty=2, price="55.00")
        self.change("pack", True, 400)
        self.clock.return_value = self.now + timedelta(days=1)
        self.change("pack", True)
        self.change("skip", False, 400)
        self.change("dispatch", True)
        self.assertNotIn("code", self.call(True)["subscriptions"][0])
        for _ in range(5):
            self.change("paid", True, 400, code="wrong")
        self.change("new_code")
        self.change("paid", True, code=self.call()["subscriptions"][0]["code"])
        self.assertEqual(DailyReceipt.objects.get().goods, 165)
        self.assertEqual(DailyReceipt.objects.get().advance_used, 6)
        self.assertEqual(DailySubscription.objects.get().delivered, 1)
        self.food.refresh_from_db()
        self.assertEqual(self.food.stock_quantity, 7)
        self.clock.return_value = self.now + timedelta(days=2)
        self.change("pack", True)
        self.change("missed", True)
        self.food.refresh_from_db()
        self.assertEqual(self.food.stock_quantity, 7)

    def test_verify_and_duplicate(self):
        from .daily_payments import record
        sub = self.start(pending=True)
        body = dict(action="verify", id=sub.pk)
        payment = dict(payment_status="SUCCESS", cf_payment_id="123", payment_currency="INR", payment_amount=42)
        with patch("orders.views._cashfree_api", side_effect=[{"order_status":"PAID", "order_id":sub.gateway_id}, [payment]]):
            self.assertEqual(self.call(False, body)["status"], "active")
        record(sub.gateway_id, dict(payment, cf_payment_id="999"))
        self.assertEqual(sub.dailypayment_set.filter(status="review").count(), 1)

    def test_rounding(self):
        from decimal import Decimal
        from .daily_payments import advance, credit
        for days in (7, 15, 30):
            sub = DailySubscription(days=days, advance=advance(Decimal("110.03"), 0, days))
            parts = []
            for sub.delivered in range(days):
                parts.append(credit(sub))
            self.assertEqual(sum(parts), sub.advance)
            self.assertLessEqual(max(parts)-min(parts), Decimal("0.01"))
