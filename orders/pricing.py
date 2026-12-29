from datetime import timedelta
from django.utils import timezone
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError

from .models import DeliverySpeedOption, PricingSettings


CENT = Decimal("0.01")


def money(amount):
    return Decimal(amount).quantize(CENT, rounding=ROUND_HALF_UP)


def _delivery_option_quote(option, item_total):
    if not option.time_text.strip():
        raise ValidationError(
            f"Set the customer-facing time for {option.get_code_display()}."
        )
    if option.code == DeliverySpeedOption.Code.FAST and option.price <= 0:
        raise ValidationError("Fast delivery must have a positive price.")

    price = money(option.price)
    free_above_amount = (
        money(option.free_above_amount)
        if option.code == DeliverySpeedOption.Code.SLOW
        and option.free_above_amount is not None
        else None
    )
    amount_until_free = (
        max(Decimal("0.00"), free_above_amount - item_total)
        if free_above_amount is not None
        else None
    )
    scheduled = option.code == DeliverySpeedOption.Code.FREE_SLOT
    slot_day = None
    if scheduled and option.slot_cutoff:
        now = timezone.localtime()
        slot_day = now.date() + timedelta(days=int(now.time() >= option.slot_cutoff))
    is_free = price == 0 or (
        free_above_amount is not None and item_total >= free_above_amount
    )
    return {
        "code": option.code,
        "name": "Scheduled" if scheduled and price else option.get_code_display(),
        "scheduledDate": slot_day.isoformat() if slot_day else "",
        "price": Decimal("0.00") if is_free else price,
        "timeText": option.time_text,
        "freeAboveAmount": free_above_amount,
        "amountUntilFree": amount_until_free,
        "isFree": is_free,
    }


def quote_order(restaurant, item_total, order_type, delivery_option="", *, preview=False):
    item_total = money(item_total)
    if item_total <= 0:
        raise ValidationError("Cart total must be greater than zero.")
    if order_type not in {"pickup", "delivery"}:
        raise ValidationError("Order type must be pickup or delivery.")
    mode = restaurant.order_mode
    if mode not in ("both", order_type):
        if not preview or mode not in ("pickup", "delivery"):
            raise ValidationError("This restaurant does not support the selected order type.")
        order_type = mode
        delivery_option = ""
    override = getattr(restaurant, f"{order_type}_commission_percent")
    rate = restaurant.commission_percentage if override is None else override
    if not 0 <= rate <= min(restaurant.max_commission_percentage, 100):
        raise ValidationError("Restaurant commission exceeds its approved maximum.")

    settings_row = PricingSettings.current()
    commission = money(
        max(
            Decimal("0") if override == 0 else settings_row.minimum_commission,
            item_total * rate / Decimal("100"),
        )
    )
    commission = min(commission, item_total)
    enabled_options = {
        option.code: option
        for option in DeliverySpeedOption.objects.filter(is_enabled=True)
    }
    delivery_options = [
        _delivery_option_quote(enabled_options[code], item_total)
        for code in (
            DeliverySpeedOption.Code.FAST,
            DeliverySpeedOption.Code.SLOW,
            DeliverySpeedOption.Code.FREE_SLOT,
        )
        if mode != "pickup" and code in enabled_options
    ]
    selected_option = None
    selected_option_quote = None
    if order_type == "delivery":
        if preview and not delivery_option and delivery_options:
            delivery_option = delivery_options[0]["code"]
        if not delivery_options:
            raise ValidationError("Home delivery is currently unavailable for this restaurant.")
        if not isinstance(delivery_option, str) or not delivery_option:
            raise ValidationError("Choose a delivery speed.")
        selected_option = enabled_options.get(delivery_option)
        if selected_option is None:
            raise ValidationError("This delivery option is unavailable.")
        selected_option_quote = next(
            option for option in delivery_options
            if option["code"] == selected_option.code
        )
        delivery_fee = selected_option_quote["price"]
    else:
        delivery_fee = Decimal("0.00")
    platform_fee = (
        settings_row.delivery_platform_fee
        if order_type == "delivery"
        else settings_row.pickup_platform_fee
    )
    fee = getattr(restaurant, f"{order_type}_processing_fee")
    if fee is not None:
        if fee < 0:
            raise ValidationError("Invalid processing fee.")
        platform_fee = money(fee)
    customer_total = money(item_total + delivery_fee + platform_fee)
    restaurant_payout = money(item_total - commission)
    online_payment_amount = money(commission + delivery_fee + platform_fee)

    return {
        "orderType": order_type,
        "itemTotal": item_total,
        "commissionPercentage": rate,
        "orderMode": mode,
        "commissionAmount": commission,
        "deliveryFee": delivery_fee,
        "deliveryOption": selected_option.code if selected_option else "",
        "deliveryOptionName": (
            selected_option_quote["name"] if selected_option else ""
        ),
        "scheduledDate": selected_option_quote["scheduledDate"] if selected_option else "",
        "deliveryTimeText": selected_option.time_text if selected_option else "",
        "deliveryOptions": delivery_options,
        "platformFee": platform_fee,
        "customerTotal": customer_total,
        "restaurantPayout": restaurant_payout,
        "gatewayAmount": online_payment_amount,
        "onlinePaymentAmount": online_payment_amount,
        "payLaterAmount": restaurant_payout,
        "payLaterRecipient": (
            "delivery partner" if order_type == "delivery" else "restaurant"
        ),
        "platformEarnings": money(
            commission + delivery_fee + platform_fee
        ),
    }
