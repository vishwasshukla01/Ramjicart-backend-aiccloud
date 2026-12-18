from datetime import timedelta
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from .models import Order, Restaurant


class ProcessRestaurantOrdersTests(TestCase):
    def test_20_day_old_completed_order_is_preserved(self):
        restaurant = Restaurant.objects.create(
            name="Order History Kitchen",
            email="order-history@example.test",
        )
        order = Order.objects.create(
            restaurant=restaurant,
            customer_name="Test Customer",
            customer_email="customer@example.test",
            customer_phone="9000000000",
            order_type=Order.OrderType.PICKUP,
            status=Order.Status.COMPLETED,
            item_total=Decimal("100.00"),
            commission_percentage=Decimal("0.00"),
            commission_amount=Decimal("0.00"),
            customer_total=Decimal("100.00"),
            restaurant_payout=Decimal("100.00"),
        )
        Order.objects.filter(pk=order.pk).update(
            created_at=timezone.now() - timedelta(days=20)
        )

        call_command("process_restaurant_orders", stdout=StringIO())

        self.assertTrue(Order.objects.filter(pk=order.pk).exists())
