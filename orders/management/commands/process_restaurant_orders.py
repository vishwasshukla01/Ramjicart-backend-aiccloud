from datetime import timedelta
import json
import logging
import time

from django.conf import settings
from django.db import close_old_connections

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from orders.models import Order
from orders.inventory import fail_pending_payment, restore_order_stock
from orders.views import _check_gateway_payment, _request_order_refund


class Command(BaseCommand):
    help = "Cancel expired restaurant orders and retry payment refunds."

    def add_arguments(self, parser):
        parser.add_argument("--loop", action="store_true")
        parser.add_argument("--interval", type=int, default=60)

    def handle(self, *args, **options):
        if not options["loop"]:
            return self.process()
        while True:
            close_old_connections()
            try:
                self.process()
            except Exception:
                logging.getLogger(__name__).exception("Order maintenance pass failed")
            finally:
                close_old_connections()
            time.sleep(max(10, options["interval"]))

    def process(self):
        now = timezone.now()
        cancel_after = now - timedelta(minutes=15)
        cancelled = 0

        pending_ids = (
            Order.objects.filter(status=Order.Status.PLACED, created_at__lte=cancel_after)
            .filter(Q(paid_at__isnull=True) | Q(paid_at__lte=cancel_after))
            .order_by("created_at").values_list("pk", flat=True)[:500]
        )
        for order_id in pending_ids:
            should_cancel = False
            with transaction.atomic():
                order = Order.objects.select_for_update().filter(
                    pk=order_id, status=Order.Status.PLACED
                ).first()
                if order is None:
                    continue
                accepted_window_start = order.paid_at or order.created_at
                if accepted_window_start <= cancel_after:
                    order.status = Order.Status.CANCELLED
                    order.rejection_reason = "Automatically cancelled because the restaurant did not accept within 15 minutes."
                    if order.gateway_payment_status == "success":
                        order.refund_status = "pending"
                    order.save(update_fields=["status", "rejection_reason", "refund_status"])
                    restore_order_stock(order)
                    should_cancel = True
            if should_cancel:
                order.refresh_from_db()
                _request_order_refund(order)
                cancelled += 1

        deadline = now - timedelta(minutes=settings.PAYMENT_HOLD_MINUTES)
        held = Order.objects.filter(
            status=Order.Status.PAYMENT_PENDING, created_at__lte=deadline
        ).order_by(F("payment_checked_at").asc(nulls_first=True), "created_at")[:100]
        for order in held:
            Order.objects.filter(pk=order.pk).update(payment_checked_at=now)
            if order.cashfree_order_id:
                if not settings.CASHFREE_ENABLED:
                    continue
                response = _check_gateway_payment(order)
                if response.status_code >= 400:
                    continue  # Gateway unavailable. Retry before releasing reserved stock.
                if json.loads(response.content).get("status") != "active":
                    continue
            fail_pending_payment(order.pk, "expired")

        retry_ids = Order.objects.filter(
            Q(refund_requested_at__isnull=True) | Q(refund_requested_at__lte=now - timedelta(minutes=2)),
            status__in=[Order.Status.CANCELLED, Order.Status.PAYMENT_FAILED],
            refund_status__in=["pending", "failed"],
            gateway_payment_status="success",
        ).exclude(cashfree_order_id="").values_list("pk", flat=True)
        for order in Order.objects.filter(pk__in=retry_ids).order_by(F("refund_requested_at").asc(nulls_first=True))[:100]:
            _request_order_refund(order)

        self.stdout.write(
            self.style.SUCCESS(
                f"Restaurant order check complete: {cancelled} auto-cancel(s)."
            )
        )
