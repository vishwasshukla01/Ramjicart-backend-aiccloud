from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from orders.models import AccountProfile
from ramjicart.browser import ACCESS, REFRESH


@override_settings(CORS_ALLOWED_ORIGINS=["https://ramjicart.in"], SESSION_COOKIE_SECURE=True)
class BrowserSessionTests(TestCase):
    def setUp(self):
        cache.delete("throttle_login_127.0.0.1")
        self.client = APIClient(enforce_csrf_checks=True)
        self.user = get_user_model().objects.create_user(
            username="customer@example.test", email="customer@example.test", password="Test-only!2026"
        )
        AccountProfile.objects.create(user=self.user, role=AccountProfile.Role.CUSTOMER, phone="9000000000")
        self.headers = dict(HTTP_ORIGIN="https://ramjicart.in", HTTP_X_REQUESTED_WITH="Ramjicart")

    def login(self):
        response = self.client.post("/api/auth/login",
            {"email": self.user.email, "password": "Test-only!2026"}, format="json", **self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Access-Control-Allow-Credentials"], "true")
        self.assertTrue(response.json()["authenticated"])
        self.assertNotIn("accessToken", response.json())
        self.assertNotIn("refreshToken", response.json())
        for name in (ACCESS, REFRESH):
            cookie = response.cookies[name]
            self.assertTrue(cookie["httponly"] and cookie["secure"])
            self.assertEqual(cookie["samesite"], "Strict")
        self.assertEqual(response.cookies[REFRESH]["path"], "/api/auth/")

    def test_session_rotation_and_logout(self):
        self.login()
        me = self.client.get("/api/auth/me", **self.headers)
        self.assertEqual(me.status_code, 200)
        self.assertIn("no-store", me["Cache-Control"])
        old = self.client.cookies[REFRESH].value
        del self.client.cookies[ACCESS]
        rotated = self.client.post("/api/auth/refresh", **self.headers)
        self.assertEqual(rotated.json(), {"authenticated": True})
        self.assertNotEqual(old, rotated.cookies[REFRESH].value)
        out = self.client.post("/api/auth/logout", {}, format="json", **self.headers)
        self.assertEqual(out.status_code, 200)
        for name in (ACCESS, REFRESH):
            self.assertEqual(out.cookies[name].value, "")
        self.assertEqual(self.client.get("/api/auth/me", **self.headers).status_code, 401)

    def test_cookie_session_requires_browser_header_and_trusted_origin(self):
        self.login()
        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)
        for origin in ("https://other.example", "null", ""):
            response = self.client.post("/api/auth/refresh", HTTP_ORIGIN=origin,
                                        HTTP_X_REQUESTED_WITH="Ramjicart")
            self.assertEqual(response.status_code, 403)

    def test_staff_password_alone_is_not_verified(self):
        if not settings.ADMIN_REQUIRE_OTP:
            self.skipTest("enforcement disabled")
        self.user.is_staff = self.user.is_superuser = True
        self.user.save()
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse("admin:index")).status_code, 302)
        from django.test import Client
        from django_otp.plugins.otp_totp.models import TOTPDevice
        from django_otp.oath import totp

        self.client = Client()
        device = TOTPDevice.objects.create(user=self.user, confirmed=True)
        credentials = {"username": self.user.username, "password": "Test-only!2026"}
        self.assertContains(self.client.post(reverse("admin:login"), credentials), "otp_token")
        credentials["otp_token"] = str(totp(device.bin_key)).zfill(6)
        credentials["otp_device"] = device.persistent_id
        self.assertEqual(self.client.post(reverse("admin:login"), credentials).status_code, 302)
        self.assertEqual(self.client.get(reverse("admin:index")).status_code, 200)


@override_settings(DEBUG=False, APPEND_SLASH=True)
class AdminRouteTests(TestCase):
    def test_admin_and_reports(self):
        root = reverse("admin:index")
        self.assertEqual(reverse("company"), root + "company/")
        self.assertEqual(reverse("sales"), root + "sales/")
        for path in (root, reverse("company"), reverse("sales")):
            response = self.client.get(path, secure=True)
            self.assertEqual(response.status_code, 302)
            self.assertTrue(response.url.startswith(reverse("admin:login")))
        self.assertEqual(self.client.get(root.rstrip("/"), secure=True).status_code, 301)
        if root != "/admin/":
            for path in ("/admin", "/admin/", "/admin/login/", "/admin/sales/", "/admin/company/"):
                self.assertEqual(self.client.get(path, secure=True).status_code, 404)

    def test_private_docs_do_not_disclose_login(self):
        if settings.PUBLIC_API_DOCS:
            self.skipTest("Public API docs enabled")
        for path in ("/api/schema/", "/api/docs/"):
            response = self.client.get(path, secure=True)
            self.assertEqual(response.status_code, 404)
            self.assertNotIn("Location", response)
