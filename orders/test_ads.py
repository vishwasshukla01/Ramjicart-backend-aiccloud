from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from .ads import record
from .models import Restaurant, AccountProfile, AdCampaign, AdView


@override_settings(CASHFREE_ENABLED=True, ADS_CHECKOUT_ENABLED=True, AD_RATE_PAISE=5)
class PromotionTests(TestCase):
    @override_settings(AD_ORDER_RATE_PAISE=20)
    def test_order_premium(self):
        from .models import Order
        args = dict(action="create", radius=3, budget=100, daily=10, placement="order")
        self.assertGreaterEqual(self.panel(**args, rate=5).status_code, 400)
        self.assertEqual(self.panel(**args, rate=20).status_code, 200)
        ad = AdCampaign.objects.get(premium=True)
        record(ad.gateway, self.payment)
        self.assertEqual(self.slot(page="home", lat=26, lng=82)["ads"], [])
        order = Order.objects.create(restaurant=self.shop, customer=self.buyer, customer_name="Buyer",
            customer_phone="0000", order_type="delivery", item_total=90, customer_total=100,
            restaurant_payout=80, commission_percentage=10, commission_amount=10,
            confirmation_code="9988", status="placed")
        self.assertEqual(len(self.slot(page="order", orderId=str(order.pk))["ads"]), 1)
        other = Restaurant.objects.create(owner=self.account("second"), approved=True,
            name="Second", email="second@example.org", latitude=26, longitude=82)
        for i in range(2):
            AdCampaign.objects.create(shop=other, approved=True, premium=True, payment=f"paid-{i}",
                headline="Special", radius=3, budget=1000, daily=100, rate=20)
        with patch("orders.ads.time", **{"time.return_value": 10}):
            offers = self.slot(page="order", orderId=str(order.pk))["ads"]
        self.assertEqual(len(offers), 2)
        self.assertEqual({item["id"] for item in offers}, {self.shop.pk, other.pk})
        with patch("orders.ads.time", **{"time.return_value": 10.99}):
            self.assertFalse(self.slot(ticket=offers[0]["ticket"])["counted"])
        for item in offers:
            with patch("orders.ads.time", **{"time.return_value": 11}):
                self.assertTrue(self.slot(ticket=item["ticket"])["counted"])
            self.assertFalse(self.slot(ticket=item["ticket"])["counted"])
        self.assertEqual(sum(a.spent for a in AdCampaign.objects.filter(shop=other)), 20)
        ad.refresh_from_db()
        self.assertEqual(ad.spent, 20)

    @override_settings(AD_ORDER_RATE_PAISE=20)
    def test_hero_rate_and_continuous_view_threshold(self):
        args = dict(action="create", radius=3, budget=100, daily=10, placement="hero")
        self.assertEqual(self.panel(**args, rate=5).status_code, 409)
        self.assertEqual(self.panel(**args, rate=20).status_code, 200)
        ad = AdCampaign.objects.get(hero=True)
        self.assertFalse(self.slot(page="hero", lat=26, lng=82)["ads"])
        record(ad.gateway, self.payment)
        for page in ("home", "rewards"):
            self.assertFalse(self.slot(page=page, lat=26, lng=82)["ads"])
        with patch("orders.ads.time") as clock:
            clock.time.return_value = 10
            ticket = self.slot(page="hero", lat=26, lng=82)["ads"][0]["ticket"]
            clock.time.return_value = 10.99
            self.assertFalse(self.slot(ticket=ticket)["counted"])
            clock.time.return_value = 11
            self.assertTrue(self.slot(ticket=ticket)["counted"])
            self.assertFalse(self.slot(ticket=ticket)["counted"])
        ad.refresh_from_db()
        self.assertEqual(ad.spent, 20)
        self.assertFalse(self.slot(page="hero", lat=26, lng=82)["ads"])

    def test_slot_counts(self):
        for i in range(3):
            shop = Restaurant.objects.create(owner=self.account("owner"+str(i)), approved=True,
                name="Shop"+str(i), email=str(i)+"@example.org", latitude=26, longitude=82)
            AdCampaign.objects.create(shop=shop, approved=True, house=True, headline="Deal",
                radius=3, budget=1000, daily=100, rate=5)
        for page, n in (("home", 1), ("rewards", 3)):
            ads = self.slot(page=page, lat=26, lng=82)["ads"]
            self.assertEqual(len({a["shop"] for a in ads}), n)

    def setUp(self):
        self.client = APIClient()
        self.seller = self.account("restaurant")
        self.buyer = self.account("customer")
        self.shop = Restaurant.objects.create(owner=self.seller, approved=True, name="Corner",
                                              email="demo@example.org", latitude=26, longitude=82)
        self.panel(action="create", radius=3, budget=100, daily=10, rate=5, house=True, payment="fake")
        self.ad = AdCampaign.objects.get()
        self.payment = dict(payment_amount="100.00", payment_currency="INR",
                            payment_status="SUCCESS", cf_payment_id="123")

    def account(self, role):
        user = get_user_model().objects.create_user(username=role)
        AccountProfile.objects.update_or_create(user=user, defaults=dict(role=role, approved=True))
        return user

    def test_restaurant_ads_cover(self):
        from tempfile import TemporaryDirectory
        from io import BytesIO
        from PIL import Image
        from django.core.files.uploadedfile import SimpleUploadedFile
        with TemporaryDirectory() as root, override_settings(MEDIA_ROOT=root):
            buffer = BytesIO()
            Image.new("RGB", (80, 40)).save(buffer, "PNG")
            self.client.force_authenticate(self.seller)
            result = self.client.post("/api/advertiser/panel", {"action":"cover",
                "cover":SimpleUploadedFile("cover.png", buffer.getvalue(), "image/png")}, format="multipart")
            self.assertEqual(result.status_code, 200, result.content)
            self.shop.refresh_from_db()
            self.assertIn(self.shop.ads_cover.name, result.json()["coverUrl"])
            self.assertTrue(self.shop.ads_cover)
            self.assertFalse(self.shop.logo)

    def panel(self, **data):
        self.client.force_authenticate(self.seller)
        return self.client.post("/api/restaurant/ads", data, format="json")

    def slot(self, **data):
        self.client.force_authenticate(self.buyer)
        res = self.client.post("/api/customer/ad", data or dict(lat=26, lng=82), format="json")
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()

    def test_direct_payment(self):
        self.assertTrue(self.ad.approved)
        self.assertFalse(self.ad.house or self.ad.payment)
        self.assertIsNone(self.slot()["ad"])
        active = dict(order_id=self.ad.gateway, order_status="ACTIVE", payment_session_id="demo")
        with patch("orders.views._cashfree_api", return_value=active) as api:
            self.assertEqual(self.panel(action="pay", id=self.ad.id).json()["paymentSessionId"], "demo")
            self.assertEqual(api.call_args.args[2]["order_amount"], 100)
        self.assertIsNone(self.slot()["ad"])
        with patch("orders.views._cashfree_api", side_effect=[dict(active, order_status="PAID"), [self.payment]]):
            self.assertTrue(self.panel(action="verify", id=self.ad.id).json()["paid"])
        self.assertFalse(self.slot()["ad"]["house"])
        self.assertTrue(record(self.ad.gateway, self.payment))
        self.assertFalse(record(self.ad.gateway, dict(self.payment, cf_payment_id="456")))

    def test_fallback(self):
        AdCampaign.objects.create(shop=self.shop, headline="Local", approved=True, house=True)
        for invalid in [dict(payment_status="FAILED"), dict(payment_amount="1"), dict(payment_currency="USD")]:
            self.assertFalse(record(self.ad.gateway, dict(self.payment, **invalid)))
        self.assertTrue(self.slot()["ad"]["house"])
        record(self.ad.gateway, self.payment)
        self.assertFalse(self.slot()["ad"]["house"])
        self.panel(action="pause", id=self.ad.pk)
        self.assertTrue(self.slot()["ad"]["house"])
        self.assertIsNone(self.slot(lat=28, lng=82)["ad"])

    def test_signed_payment_event(self):
        import base64
        import hashlib
        import hmac
        import json
        from django.urls import reverse
        body = json.dumps({"data": {"order": {"order_id": self.ad.gateway}, "payment": self.payment}})
        sig = base64.b64encode(hmac.new(b"local", ("123"+body).encode(), hashlib.sha256).digest()).decode()
        with override_settings(CASHFREE_SECRET_KEY="local"):
            for signature, status in [("invalid", 401), (sig, 200), (sig, 200)]:
                response = self.client.post(reverse("cashfree-webhook"), body, content_type="application/json",
                    HTTP_X_WEBHOOK_TIMESTAMP="123", HTTP_X_WEBHOOK_SIGNATURE=signature)
                self.assertEqual(response.status_code, status)
        self.ad.refresh_from_db()
        self.assertEqual(self.ad.payment, "123")

    def test_viewer_limit(self):
        self.assertEqual(self.panel(action="create", radius=2, budget=100, daily=10,
                                    rate=5, viewLimit=30).status_code, 200)
        self.assertEqual(AdCampaign.objects.last().daily, 150)
        self.assertEqual(self.panel(action="limit", id=self.ad.id, viewLimit=0).status_code, 400)
        self.panel(action="limit", id=self.ad.id, viewLimit=1)
        record(self.ad.gateway, self.payment)
        with patch("orders.ads.time", **{"time.return_value": 10}):
            ticket = self.slot()["ad"]["ticket"]
        self.assertTrue(self.slot(ticket=ticket)["counted"])
        self.buyer = get_user_model().objects.create_user(username="another")
        AccountProfile.objects.update_or_create(user=self.buyer, defaults=dict(role="customer", approved=True))
        self.assertIsNone(self.slot()["ad"])
        self.panel(action="limit", id=self.ad.id, viewLimit=2)
        self.assertIsNotNone(self.slot()["ad"])

    def test_daily_cap(self):
        from django.utils import timezone
        record(self.ad.gateway, self.payment)
        AdCampaign.objects.update(today=1000, day=timezone.localdate())
        self.assertIsNone(self.slot()["ad"])

    def test_disabled_checkout(self):
        with override_settings(ADS_CHECKOUT_ENABLED=False):
            self.assertEqual(self.panel(action="pay", id=self.ad.id).status_code, 503)

    def test_charge_once(self):
        record(self.ad.gateway, self.payment)
        with patch("orders.ads.time", **{"time.return_value": 10}):
            ticket = self.slot()["ad"]["ticket"]
            self.assertFalse(self.slot(ticket=ticket)["counted"])
        self.assertTrue(self.slot(ticket=ticket)["counted"])
        self.assertFalse(self.slot(ticket=ticket)["counted"])
        self.ad.refresh_from_db()
        self.assertEqual(self.ad.spent, 5)
        self.assertEqual(AdView.objects.count(), 1)

    def test_limits_and_owner_block(self):
        record(self.ad.gateway, self.payment)
        ticket = self.slot()["ad"]["ticket"]
        AdCampaign.objects.update(spent=10000)
        self.assertFalse(self.slot(ticket=ticket)["counted"])
        self.assertIsNone(self.slot()["ad"])
        AdCampaign.objects.update(spent=0, approved=False)
        self.panel(action="resume", id=self.ad.id)
        self.assertIsNone(self.slot()["ad"])
