from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from .models import Ad, AdEvent, AdPayment


@override_settings(REST_FRAMEWORK={
    "DEFAULT_AUTHENTICATION_CLASSES": ["rest_framework.authentication.SessionAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.AllowAny"],
    "DEFAULT_THROTTLE_CLASSES": ["rest_framework.throttling.ScopedRateThrottle"],
    "DEFAULT_THROTTLE_RATES": {"ads_public": "60/minute", "ads_events": "60/minute"},
})
class AdsAPITests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.admin = get_user_model().objects.create_user(username="ads-admin", password="test-password", is_staff=True)
        now = timezone.now()
        self.ad = Ad.objects.create(
            title="Sample offer", link_url="https://example.test/offer", placement=Ad.Placement.BOTH,
            target_pincodes=["110001"], start_at=now - timedelta(days=1), end_at=now + timedelta(days=1),
            status=Ad.Status.ACTIVE, rate_per_view=Decimal("0.01"), rate_per_click=Decimal("0.02"),
            rate_per_like=Decimal("0.03"), total_budget=Decimal("10.00"), max_views_per_user_per_day=10,
        )
        AdPayment.objects.create(ad=self.ad, amount=Decimal("10.00"), reference="paid", confirmed_by=self.admin)
        self.device_id = "test-device-123456"

    def event(self, event_type, *, ad=None, device=None, duration=1200):
        device = device or self.device_id
        payload = {"type": event_type, "device_id": device, "pincode": "110001", "duration_ms": duration}
        if event_type == "VIEW":
            response = self.client.get(f"/api/ads?placement=HOME_BANNER&pincode=110001&device_id={device}")
            payload["view_token"] = next(row["view_token"] for row in response.json()["ads"] if row["id"] == (ad or self.ad).pk)
        if event_type == "VIEW":
            with patch("ads.views.timezone.now", return_value=timezone.now() + timedelta(seconds=2)):
                return self.client.post(f"/api/ads/{(ad or self.ad).pk}/events", payload, format="json")
        return self.client.post(f"/api/ads/{(ad or self.ad).pk}/events", payload, format="json")

    def test_only_approved_active_ads_are_served_and_pincode_matches(self):
        Ad.objects.create(
            title="Draft", link_url="https://example.test", placement=Ad.Placement.HOME_BANNER,
            target_pincodes=["ALL"], start_at=self.ad.start_at, end_at=self.ad.end_at,
        )
        Ad.objects.create(
            title="Approved but unpaid", link_url="https://example.test/awaiting-payment",
            placement=Ad.Placement.HOME_BANNER, target_pincodes=["110001"],
            start_at=self.ad.start_at, end_at=self.ad.end_at, status=Ad.Status.APPROVED,
        )
        all_pin_ad = Ad.objects.create(
            title="All PIN offer", link_url="https://example.test/all", placement=Ad.Placement.BOTH,
            target_pincodes=["ALL"], start_at=self.ad.start_at, end_at=self.ad.end_at,
            status=Ad.Status.ACTIVE, total_budget=Decimal("1.00"),
        )
        AdPayment.objects.create(ad=all_pin_ad, amount=Decimal("1.00"), reference="all-pins-paid", confirmed_by=self.admin)
        wrong_pin = self.client.get("/api/ads?placement=HOME_BANNER&pincode=560001&device_id=test-device-123456")
        matching = self.client.get("/api/ads?placement=HOME_BANNER&pincode=110001&device_id=test-device-123456")
        self.assertEqual({row["id"] for row in wrong_pin.json()["ads"]}, {all_pin_ad.pk})
        self.assertEqual({row["id"] for row in matching.json()["ads"]}, {self.ad.pk, all_pin_ad.pk})

    def test_view_dedupe_and_budget_cannot_go_negative(self):
        self.ad.total_budget = Decimal("0.02")
        self.ad.save(update_fields=["total_budget"])
        self.ad.payments.update(amount=Decimal("0.02"))
        first = self.event("VIEW")
        duplicate = self.event("VIEW")
        another_device = self.event("VIEW", device="other-device-123456")
        self.ad.refresh_from_db()
        self.assertTrue(first.json()["billable"])
        self.assertFalse(duplicate.json()["billable"])
        self.assertEqual(another_device.json()["remaining_budget"], "0.0000")
        self.assertGreaterEqual(sum((event.amount_charged for event in self.ad.events.all()), Decimal("0")), Decimal("0"))
        self.assertEqual(self.ad.status, Ad.Status.COMPLETED)
        hidden = self.client.get("/api/ads?placement=HOME_BANNER&pincode=110001&device_id=new-device-123456")
        self.assertEqual(hidden.json()["ads"], [])

    def test_view_requires_one_second_and_raw_event_is_kept(self):
        response = self.event("VIEW", duration=500)
        self.assertFalse(response.json()["billable"])
        event = self.ad.events.get()
        self.assertEqual(event.amount_charged, Decimal("0"))
        self.assertFalse(event.billable)

    def test_view_duration_without_server_issued_token_is_not_billable(self):
        response = self.client.post(
            f"/api/ads/{self.ad.pk}/events",
            {"type": "VIEW", "device_id": self.device_id, "pincode": "110001", "duration_ms": 5000},
            format="json",
        )
        self.assertFalse(response.json()["billable"])

    def test_daily_frequency_cap_is_enforced_at_event_endpoint(self):
        self.ad.max_views_per_user_per_day = 1
        self.ad.save(update_fields=["max_views_per_user_per_day"])
        fixed_now = timezone.now().replace(hour=12, minute=0, second=0, microsecond=0)
        url = f"/api/ads?placement=HOME_BANNER&pincode=110001&device_id={self.device_id}"
        with patch("ads.views.timezone.now", return_value=fixed_now):
            first_list = self.client.get(url)
            first_token = next(row["view_token"] for row in first_list.json()["ads"] if row["id"] == self.ad.pk)
            second_list = self.client.get(url)
            second_token = next(row["view_token"] for row in second_list.json()["ads"] if row["id"] == self.ad.pk)
            first_payload = {
                "type": "VIEW", "device_id": self.device_id, "pincode": "110001",
                "duration_ms": 1200, "view_token": first_token,
            }
            second_payload = {**first_payload, "view_token": second_token}
            with patch("ads.views.timezone.now", return_value=fixed_now + timedelta(seconds=2)):
                first = self.client.post(f"/api/ads/{self.ad.pk}/events", first_payload, format="json")
            self.ad.events.update(created_at=fixed_now - timedelta(minutes=31))
            with patch("ads.views.timezone.now", return_value=fixed_now + timedelta(seconds=4)):
                second = self.client.post(f"/api/ads/{self.ad.pk}/events", second_payload, format="json")
        self.assertTrue(first.json()["billable"])
        self.assertFalse(second.json()["billable"])

    def test_like_unlike_and_relike_charge_only_first_like(self):
        first = self.event("LIKE")
        unlike = self.client.post(f"/api/ads/{self.ad.pk}/unlike", {"device_id": self.device_id}, format="json")
        again = self.event("LIKE")
        self.assertEqual(first.json()["amount_charged"], "0.0300")
        self.assertFalse(unlike.json()["refunded"])
        self.assertEqual(again.json()["amount_charged"], "0.0000")
        self.assertEqual(self.ad.events.filter(type=AdEvent.Type.LIKE).count(), 3)

    def test_admin_endpoints_require_staff(self):
        denied = self.client.get("/api/admin/ads")
        self.assertEqual(denied.status_code, 403)
        self.client.force_authenticate(self.admin)
        allowed = self.client.get("/api/admin/ads")
        self.assertEqual(allowed.status_code, 200)

    def test_repeated_clicks_charge_only_once_inside_window(self):
        first = self.event("CLICK")
        second = self.event("CLICK")
        self.assertEqual(first.json()["amount_charged"], "0.0200")
        self.assertEqual(second.json()["amount_charged"], "0.0000")
        self.assertEqual(self.ad.events.filter(type=AdEvent.Type.CLICK).count(), 2)

    @override_settings(REST_FRAMEWORK={
        "DEFAULT_AUTHENTICATION_CLASSES": ["rest_framework.authentication.SessionAuthentication"],
        "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.AllowAny"],
        "DEFAULT_THROTTLE_CLASSES": [],
        "DEFAULT_THROTTLE_RATES": {"ads_public": "2/minute", "ads_events": "2/minute"},
    })
    def test_public_ads_endpoint_is_throttled(self):
        from .views import AdsPublicThrottle

        url = "/api/ads?placement=HOME_BANNER&pincode=110001&device_id=throttle-device-123"
        request_options = {"REMOTE_ADDR": "198.51.100.44"}
        with patch.object(AdsPublicThrottle, "THROTTLE_RATES", {"ads_public": "2/minute"}):
            self.assertEqual(self.client.get(url, **request_options).status_code, 200)
            self.assertEqual(self.client.get(url, **request_options).status_code, 200)
            self.assertEqual(self.client.get(url, **request_options).status_code, 429)
