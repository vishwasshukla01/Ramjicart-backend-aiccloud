"""Stock reservation rollback. Call restore_order_stock only on a locked status transition."""
from django.db import transaction
from django.db.models import Case, F, Sum, When
from django.dispatch import Signal

from .models import Food, Order

low_stock = Signal()


@transaction.atomic
def fail_pending_payment(pk, reason):
    order = Order.objects.select_for_update().filter(pk=pk, status=Order.Status.PAYMENT_PENDING).first()
    if not order:
        return False
    order.status = Order.Status.PAYMENT_FAILED
    order.gateway_payment_status = reason
    order.save(update_fields=["gateway_payment_status", "status"])
    restore_order_stock(order)
    return True


def restore_order_stock(order):
    from .rewards import release
    release(order)
    quantities = (
        order.items.filter(food__stock_quantity__isnull=False)
        .values("food_id")
        .annotate(quantity=Sum("quantity")).order_by("food_id")
    )
    for row in quantities:
        Food.objects.filter(pk=row["food_id"]).update(
            stock_quantity=F("stock_quantity") + row["quantity"],
            available=Case(When(stock_quantity=0, archived=False, then=True), default=F("available")),
        )


def deduct_locked_stock(order, foods, quantities):
    """Apply one deduction per locked product and signal threshold crossings."""
    changed, low = [], []
    for pk, quantity in quantities.items():
        food = foods[pk]
        if food.stock_quantity is None:
            continue
        previous = food.stock_quantity
        food.stock_quantity -= quantity
        if food.stock_quantity == 0:
            food.available = False
        if previous > 0 and (food.stock_quantity == 0 or previous > 2 >= food.stock_quantity):
            low.append(food)
        changed.append(food)
    if changed:
        Food.objects.bulk_update(changed, ["stock_quantity", "available"])
    for food in low:
        low_stock.send(sender=Food, order=order, food=food)
