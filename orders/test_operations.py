from html import unescape
import re
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.core.exceptions import ValidationError

from .models import Category, Food, Order, Restaurant
from .views import _order_items


class OperationsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_superuser(username="owner")
        cls.shop = Restaurant.objects.create(name="Market", email="store@example.test", approved=True)
        cls.category = Category.objects.create(name="Test meals")
        cls.products = [Food.objects.create(name=f"Roll {i}", category=cls.category, restaurant=cls.shop,
                                           price=Decimal("80.00"), stock_quantity=2) for i in range(10)]
        cls.order = Order.objects.create(
            customer=cls.owner, customer_name="Test", customer_phone="1234",
            restaurant=cls.shop, order_type="pickup", status="completed",
            item_total=80, commission_percentage=5, commission_amount=4, platform_fee=10,
            customer_total=90, restaurant_payout=76, order_day=timezone.localdate(),
            cashfree_payment_session_id="private-session-sentinel", confirmation_code="9876",
        )

    def verified_login(self, user):
        from django_otp import DEVICE_ID_SESSION_KEY
        from django_otp.plugins.otp_totp.models import TOTPDevice
        self.client.force_login(user)
        device = TOTPDevice.objects.create(user=user, confirmed=True)
        session = self.client.session
        session[DEVICE_ID_SESSION_KEY] = device.persistent_id
        session.save()

    def test_overview_and_filters(self):
        self.verified_login(self.owner)
        response = self.client.get(reverse("admin:index"), {"days": "7"})
        self.assertContains(response, "\u20b990.00")
        self.assertContains(response, "\u20b976.00")
        section = response.content.decode().split('class="rc-overview">')[1].split("</section>")[0]
        for url in re.findall(r'href="(/admin/[^"]+)"', section):
            with self.subTest(url=url):
                listing = self.client.get(unescape(url))
                self.assertEqual(listing.status_code, 200)
                if "order_type=pickup" in url and "created_at__gte" in url:
                    self.assertEqual(listing.context["cl"].result_count, 1)
                if "status=ready_for_pickup" in url:
                    self.assertEqual(listing.context["cl"].result_count, 0)
        detail = self.client.get(reverse("admin:orders_order_change", args=[self.order.pk]))
        self.assertContains(detail, "Restaurant settlement")
        self.assertNotContains(detail, "private-session-sentinel")
        self.assertNotContains(detail, "confirmation_code")

    def test_settlement_requires_reference_and_completion(self):
        from .admin import OrderOperationsForm
        data = {"settlement_status": "settled", "settlement_reference": ""}
        self.assertFalse(OrderOperationsForm(data, instance=self.order).is_valid())
        data["settlement_reference"] = "receipt-test"
        self.assertTrue(OrderOperationsForm(data, instance=self.order).is_valid())
        self.order.status = "placed"
        self.assertFalse(OrderOperationsForm(data, instance=self.order).is_valid())

    def test_staff_without_permissions(self):
        staff = get_user_model().objects.create_user(username="helper", is_staff=True)
        self.verified_login(staff)
        response = self.client.get(reverse("admin:index"))
        self.assertNotContains(response, "Customer bills")
        self.assertNotContains(response, "Awaiting approval")
        self.assertEqual(self.client.get(reverse("admin:orders_order_changelist")).status_code, 403)


    def test_cart_uses_two_queries_for_one_or_ten_lines(self):
        for size in (1, 10):
            data = {"items": [{"foodId": p.pk, "quantity": 1} for p in self.products[:size]]}
            with self.assertNumQueries(2):
                self.assertEqual(len(_order_items(data)), size)
        line = {"foodId": self.products[0].pk, "quantity": 1}
        with self.assertRaises(ValidationError):
            _order_items({"items": [line, line, line]})

    def test_customer_order_and_payment_boundaries(self):
        from rest_framework.test import APIClient
        from rest_framework_simplejwt.tokens import RefreshToken
        from .models import AccountProfile

        other = get_user_model().objects.create_user(username="another-customer")
        AccountProfile.objects.create(user=other, role=AccountProfile.Role.CUSTOMER, phone="9100000001")
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(other).access_token}")
        path = f"/api/customer/orders/{self.order.pk}"
        self.assertEqual(client.get(path + "/payment-status").status_code, 404)
        self.assertEqual(client.post(path + "/cancel", {}, format="json").status_code, 404)
        self.assertEqual(client.get("/api/restaurant/orders").status_code, 403)
        self.assertEqual(client.get("/api/delivery/dashboard").status_code, 403)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "completed")

    def test_handover_rechecks_assignment_before_completion(self):
        from .views import _confirm_order_with_code
        self.order.status = Order.Status.READY_FOR_PICKUP
        self.order.save(update_fields=["status"])
        second = Restaurant.objects.create(name="Second", email="second@example.test")
        Order.objects.filter(pk=self.order.pk).update(restaurant=second)
        result = _confirm_order_with_code(self.order, "9876", "Pickup", {Order.Status.READY_FOR_PICKUP})
        self.assertEqual(result.status_code, 409)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.READY_FOR_PICKUP)
