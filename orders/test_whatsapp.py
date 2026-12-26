from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from .models import AccountProfile, PhoneChallenge, WhatsAppPolicy


@override_settings(WA_LOGIN=True, FIREBASE_AUTH_ENABLED=True)
class WhatsAppTests(TestCase):
    mobile = "9876543210"

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        WhatsAppPolicy.objects.create(enabled=True)
        self.sender = self.enterContext(patch("orders.whatsapp.deliver", return_value=True))
        self.identity = {"uid": "test-google", "email": "demo@gmail.com", "provider": "google.com"}
        self.enterContext(patch("orders.whatsapp._firebase_identity", return_value=(self.identity, None)))

    def post(self, path, **fields):
        return self.client.post("/api/auth/" + path, {"mobile": self.mobile, **fields},
            content_type="application/json", HTTP_ORIGIN="http://testserver", HTTP_X_REQUESTED_WITH="Ramjicart")

    def send(self):
        res = self.post("whatsapp/send")
        self.assertEqual(res.status_code, 200, res.content)
        return self.sender.call_args.args[1]

    def signup(self, ticket):
        return self.post("register", ticket=ticket, fullname="Customer", terms=True)

    def test_signup_and_login(self):
        code = self.send()
        ticket = self.post("login", otp=code).json()["ticket"]
        self.assertEqual(self.post("login", otp=code).status_code, 400)
        self.assertEqual(self.signup("invalid").status_code, 403)
        result = self.signup(ticket)
        self.assertIn("rc_access", result.cookies)
        self.assertNotIn("accessToken", result.json())
        self.assertEqual(self.signup(ticket).status_code, 403)
        PhoneChallenge.objects.update(sent=timezone.now()-timedelta(minutes=6))
        res = self.post("login", otp=self.send())
        self.assertTrue(res.json()["authenticated"])
        self.assertEqual(AccountProfile.objects.count(), 1)

    def test_other_google_account(self):
        self.signup(self.post("login", otp=self.send()).json()["ticket"])
        PhoneChallenge.objects.update(sent=timezone.now()-timedelta(minutes=6))
        res = self.post("login", otp=self.send(), googleEmail="different@gmail.com")
        self.assertEqual(res.status_code, 403)
        self.assertNotIn("rc_access", res.cookies)

    def test_wait_and_expiry(self):
        code = self.send()
        self.assertEqual(self.post("whatsapp/send").status_code, 429)
        self.sender.assert_called_once()
        PhoneChallenge.objects.update(sent=timezone.now()-timedelta(minutes=11))
        self.assertEqual(self.post("login", otp=code).status_code, 400)
        self.send()
        PhoneChallenge.objects.update(count=6, sent=timezone.now()-timedelta(minutes=6))
        self.assertEqual(self.post("whatsapp/send").status_code, 429)

    def test_failed_attempt_limit(self):
        self.send()
        for i in range(5):
            self.assertEqual(self.post("login", otp="bad").status_code, 400)
        self.assertFalse(PhoneChallenge.objects.get().digest)

    def test_legacy_phone_needs_matching_google(self):
        user = get_user_model().objects.create_user("old", email="original@gmail.com")
        profile = AccountProfile.objects.create(user=user, phone=self.mobile, role="customer")
        ticket = self.post("login", otp=self.send()).json()["ticket"]
        self.assertEqual(self.signup(ticket).status_code, 409)
        self.identity["email"] = user.email
        self.assertEqual(self.signup(ticket).status_code, 200)
        profile.refresh_from_db()
        self.assertEqual(profile.verified_mobile, self.mobile)
        self.assertEqual(AccountProfile.objects.count(), 1)

    def test_disabled_and_failure(self):
        self.sender.return_value = False
        self.assertEqual(self.post("whatsapp/send").status_code, 503)
        self.assertFalse(PhoneChallenge.objects.get().digest)
        WhatsAppPolicy.objects.update(enabled=False)
        self.assertEqual(self.post("whatsapp/send").status_code, 503)

    def test_non_google_and_missing_proof(self):
        self.assertEqual(self.signup("").status_code, 403)
        self.identity["provider"] = "password"
        ticket = self.post("login", otp=self.send()).json()["ticket"]
        self.assertEqual(self.signup(ticket).status_code, 403)
