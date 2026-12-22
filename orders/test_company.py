from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from .models import DailyPlan, DailyReceipt, DailySubscription, Food, Order, OrderItem, Restaurant, SupportTicket


class CompanyDeskTests(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user(username="staff", is_staff=True)
        self.client.force_login(self.staff)
        self.shop = Restaurant.objects.create(name="Morning Dairy", email="milk@example.test")
        self.food = Food.objects.create(restaurant=self.shop, name="Milk", price=50)
        self.order = Order.objects.create(customer=self.staff, restaurant=self.shop, status="completed",
            order_type="delivery", item_total=100, commission_percentage=5, commission_amount=5,
            delivery_fee=10, platform_fee=2, customer_total=112, restaurant_payout=95, confirmation_code="8765")

    def test_support(self):
        self.assertEqual(self.client.get("/admin/company/").status_code, 403)
        self.staff.groups.add(Group.objects.get(name="Ramjicart Support"))
        self.assertContains(self.client.get("/admin/company/"), self.shop.name)
        page = self.client.get("/admin/company/", {"shop": self.shop.pk})
        self.assertContains(page, str(self.order.pk))
        self.assertNotContains(page, "8765</")
        self.assertEqual(self.client.get("/admin/sales/?download=csv").status_code, 403)
        self.assertEqual(self.client.get("/admin/orders/order/").status_code, 403)
        url = "/admin/orders/supportticket/add/"
        self.assertEqual(self.client.get(url).status_code, 200)
        result = self.client.post(url, {"restaurant": self.shop.pk, "order": str(self.order.pk),
            "subject": "Missing item", "description":"Bread missing", "assigned_to":self.staff.pk,
            "state":"open", "_save":"Save"})
        self.assertEqual(result.status_code, 302)
        ticket = SupportTicket.objects.get()
        self.assertEqual(ticket.created_by, self.staff)
        ticket.state = "resolved"
        with self.assertRaises(ValidationError):
            ticket.full_clean()
        ticket.resolution = "Delivered"
        ticket.full_clean()
        ticket.restaurant = Restaurant.objects.create(name="Other", email="other@example.test")
        with self.assertRaises(ValidationError):
            ticket.full_clean()

    def test_report(self):
        self.staff.groups.add(Group.objects.get(name="Ramjicart Finance"))
        self.assertEqual(self.client.get("/admin/company/").status_code, 403)
        for label in ("Dairy", "=Bread"):
            OrderItem.objects.create(order=self.order, food=self.food, food_name="pack", quantity=1,
                unit_price=50, line_total=50, sale_category=label)
        sub = DailySubscription.objects.create(customer=self.staff, plan=DailyPlan.objects.create(food=self.food),
            price=50, fee=3, slot="morning", days=7, next_day=timezone.localdate())
        DailyReceipt.objects.create(subscription=sub, day=timezone.localdate(), goods=70, fee=3,
            sale_category="Dairy", extra_category="Fruit", extra_sales=20, advance_used=5)
        page = self.client.get("/admin/sales/")
        self.assertContains(page, "Fruit")
        summary = dict(page.context["summary"])
        self.assertEqual(summary["Delivery fees"], 13)
        self.assertEqual(summary["Daily handover amount"], 68)
        self.assertEqual(sum(r[3] for r in page.context["rows"]), Decimal("170"))
        csv = self.client.get("/admin/sales/?download=csv").content.decode()
        self.assertIn("'=Bread", csv)
        self.order.status = "cancelled"
        self.order.save(update_fields=["status"])
        self.assertEqual(dict(self.client.get("/admin/sales/").context["summary"])["Delivery fees"], 3)
