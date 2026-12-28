from io import BytesIO
import json
from unittest.mock import patch

from django.test import SimpleTestCase, RequestFactory, override_settings

from .turnstile import ACTIONS, check_request, public_settings


@override_settings(TURNSTILE_ENABLED=True, TURNSTILE_SITE_KEY="public",
                   TURNSTILE_SECRET_KEY="private", TURNSTILE_HOSTS=["ramjicart.in"])
class VerificationTests(SimpleTestCase):
    def test_missing(self):
        for path in ACTIONS:
            self.assertEqual(check_request(RequestFactory().post(path)).status_code, 403)
        self.assertIsNone(check_request(RequestFactory().post("/api/auth/refresh")))
        self.assertIsNone(check_request(RequestFactory().get("/api/customer/orders")))
        self.assertNotIn("private", json.dumps(public_settings()))

    @override_settings(TURNSTILE_ENABLED=False)
    def test_off(self):
        self.assertIsNone(public_settings())
        self.assertIsNone(check_request(RequestFactory().post("/api/auth/login")))

    @patch("orders.turnstile.urlopen")
    def test_verify(self, send):
        req = RequestFactory().post("/api/auth/login", HTTP_X_TURNSTILE_TOKEN="test")
        valid = dict(success=True, hostname="ramjicart.in", action="login")
        for change in [dict(success=False), dict(hostname="example.com"), dict(action="otp"), {}]:
            send.return_value = BytesIO(json.dumps(valid | change).encode())
            result = check_request(req)
            if change:
                self.assertEqual(result.status_code, 403)
            else:
                self.assertIsNone(result)
        send.side_effect = TimeoutError()
        self.assertEqual(check_request(req).status_code, 503)
