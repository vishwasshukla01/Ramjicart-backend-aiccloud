"""Self-delivery, cash on handover. One live occurrence per subscription."""
import re
import secrets
import uuid
from django.conf import settings
from . import daily_payments as payments
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.utils import timezone

from . import views
from .models import AccountProfile, DailyAccess, DailyPlan, DailyReceipt, DailySubscription, Food

TOMORROW = timedelta(days=1)
SLOTS = {"morning": (6, 9), "evening": (17, 20)}
LOCKED = ("packing", "out")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def eligible(food):
    return (food.available and not food.archived and food.quantity_unit == "piece"
            and not food.variants and not food.addons and food.price > 0
            and not (food.category and views._is_non_veg_category(food.category.name)))


def product(food, request):
    return dict(id=food.pk, name=food.name, price=str(food.price),
                image=views._food_image_url(food, request))


def pins(access):
    return [pin.strip() for pin in access.pincodes.split(",")]


def schedule(sub, now):
    if sub.state != "active":
        return sub.next_day
    # Unpacked missed deliveries roll forward without consuming a credit.
    earliest = now.date() + timedelta(days=int(now.hour >= SLOTS[sub.slot][1]))
    return max(earliest, sub.next_day, sub.paused_until or date.min)


def entry(sub, now, seller):
    day = schedule(sub, now)
    extra = sub.extra if sub.extra.get("day") == str(day) else {}
    row = dict(id=sub.pk, revision=sub.revision, title=sub.title, slot=sub.slot,
               shop=sub.plan.food.restaurant.name, state=sub.state, day=day, days=sub.days,
               delivered=sub.delivered, paused=sub.paused_until if sub.paused_until and sub.paused_until > now.date() else None,
               price=sub.price, fee=sub.fee, extra=extra,
               advance=sub.advance, credit=payments.credit(sub),
               total=sub.price + sub.fee - payments.credit(sub) + Decimal(extra.get("amount", "0")))
    if seller:
        row.update(address=sub.address, phone=sub.phone, pin=sub.pincode)
    else:
        row.update(locked=sub.attempts >= 5, code=sub.code, shopId=sub.plan.food.restaurant_id)
    return row


def dashboard(request, shop, access, now):
    seller = shop is not None
    subs = DailySubscription.objects.select_related("plan__food__restaurant")
    plans = DailyPlan.objects.select_related("food__restaurant", "food__category")
    foods = Food.objects.filter(available=True, archived=False).select_related("category")
    if seller:
        subs = subs.filter(plan__food__restaurant=shop, state__in=["active", *LOCKED])
        plans = plans.filter(food__restaurant=shop)
        foods = foods.filter(restaurant=shop)
    else:
        subs = subs.filter(customer=request.user).exclude(state__in=["complete", "cancelled"])
        pin = request.GET.get("pin", "")
        plans = plans.filter(enabled=True, food__restaurant__approved=True,
                             food__restaurant__accepting_orders=True,
                             food__restaurant__dailyaccess__enabled=True,
                             food__restaurant__dailyaccess__pincodes__contains=pin
                             ).select_related("food__restaurant__dailyaccess") if re.fullmatch("[1-9][0-9]{5}", pin) else plans.none()
        foods = foods.filter(restaurant_id__in=subs.values("plan__food__restaurant_id"))
    cards = []
    for plan in plans:
        food = plan.food
        if not seller and (not eligible(food) or pin not in pins(food.restaurant.dailyaccess)):
            continue
        cards.append(dict(product(food, request), plan=plan.pk, fee=plan.fee, shop=food.restaurant.name,
                          enabled=plan.enabled, slots=[s for s in SLOTS if getattr(plan, s)]))
    rows = [entry(sub, now, seller) for sub in subs.order_by("next_day", "pk")]
    items = [dict(product(f, request), shopId=f.restaurant_id) for f in foods if eligible(f)]
    response = JsonResponse(dict(today=now.date(), plans=cards, subscriptions=rows, items=items,
                             pins=pins(access) if seller else []))
    response["Cache-Control"] = "private, no-store"
    return response


def save_plan(shop, data):
    food = Food.objects.select_for_update().get(pk=int(data["food"]), restaurant=shop)
    if data.get("action") == "disable":
        DailyPlan.objects.filter(food=food).update(enabled=False)
        return
    require(eligible(food), "Choose an available fixed-price pack without variants or add-ons.")
    fee = Decimal(str(data["fee"]))
    require(fee.is_finite() and 0 <= fee <= 9999 and fee == fee.quantize(Decimal(".01")), "Invalid delivery fee.")
    slots = data["slots"]
    require(isinstance(slots, list) and slots and all(s in SLOTS for s in slots), "Select a delivery slot.")
    DailyPlan.objects.update_or_create(food=food, defaults=dict(fee=fee, enabled=True,
        morning="morning" in slots, evening="evening" in slots))


def subscribe(user, data, now):
    get_user_model().objects.select_for_update().get(pk=user.pk)
    require(DailySubscription.objects.filter(customer=user, state__in=["pending", "review", "active", *LOCKED]).count() < 10,
            "Manage your current plans before adding more.")
    Food.objects.select_for_update().get(dailyplan__pk=int(data["plan"]))
    plan = DailyPlan.objects.select_for_update(of=("self",)).select_related(
        "food__restaurant", "food__category").get(pk=int(data["plan"]), enabled=True)
    food = plan.food
    shop = food.restaurant
    access = DailyAccess.objects.get(restaurant=shop, enabled=True)
    require(shop.approved and shop.accepting_orders and eligible(food), "Plan unavailable.")
    require(data["pin"] in pins(access), "This PIN is outside the delivery area.")
    require(data["price"] == str(food.price) and data["fee"] == str(plan.fee)
            and data["title"] == food.name, "Plan changed. Refresh and review price.")
    slot, days = data["slot"], int(data["days"])
    require(slot in SLOTS and getattr(plan, slot) and days in (7, 15, 30), "Check slot and duration.")
    require(re.fullmatch("[6-9][0-9]{9}", data["phone"]), "Enter a valid mobile number.")
    address = data["address"].strip()
    require(8 <= len(address) <= 300, "Include house number and locality.")
    start = date.fromisoformat(data["start"])
    require(now.date() < start <= now.date() + timedelta(days=30), "Choose a start within the next 30 days.")
    amount = payments.advance(food.price, plan.fee, days)
    require(amount >= 1 and data.get("terms") is True and data.get("advance") == str(amount),
            "Please review and accept the 10% advance before paying.")
    return DailySubscription.objects.create(plan=plan, customer=user, slot=slot, days=days,
        sale_category=food.category.name if food.category else "Uncategorised",
        state="pending", gateway_id="daily_" + uuid.uuid4().hex, advance=amount, terms_accepted_at=now,
        next_day=start, title=food.name, price=food.price, fee=plan.fee,
        phone=data["phone"], address=address, pincode=data["pin"])


def customer_action(sub, data, now):
    if sub.state == "pending" and data["action"] == "abandon":
        sub.state = "cancelled"
        sub.session_id = ""
        return
    if data["action"] == "new_code" and sub.state == "out" and sub.attempts >= 5:
        sub.code = f"{secrets.randbelow(1000000):06d}"
        sub.attempts = 0
        return
    require(sub.state == "active", "Changes close when packing starts.")
    day = schedule(sub, now)
    action = data["action"]
    if action == "cancel":
        sub.state = "cancelled"
        sub.dailypayment_set.filter(status="paid").update(status="cancel_review")
    elif action == "pause":
        until = date.fromisoformat(data["until"])
        require(day < until <= day + timedelta(days=90), "Choose a later return date within 90 days.")
        sub.paused_until = until
    elif action == "resume":
        require(sub.paused_until and sub.paused_until > now.date(), "Plan is not paused.")
        sub.next_day = max(sub.next_day, now.date() + TOMORROW)
        sub.paused_until = None
    elif action == "skip":
        sub.next_day = day + TOMORROW
    elif action == "extra":
        require(str(day) == data["day"], "Delivery changed. Refresh first.")
        food = Food.objects.select_for_update().get(pk=int(data["food"]), restaurant_id=sub.plan.food.restaurant_id)
        qty = int(data["qty"])
        require(eligible(food) and 1 <= qty <= 5 and str(food.price) == data["price"], "Review price and quantity.")
        sub.extra = dict(category=food.category.name if food.category else "Uncategorised",
                         id=food.pk, name=food.name, qty=qty, amount=str(food.price * qty), day=str(day))
        return
    else:
        require(action == "remove", "Invalid action.")
    sub.extra = {}


def stock(sub, restore=False):
    quantities = {sub.plan.food_id: 1}
    if sub.extra:
        pk = sub.extra["id"]
        quantities[pk] = quantities.get(pk, 0) + sub.extra["qty"]
    foods = Food.objects.select_for_update().filter(pk__in=quantities,
        restaurant_id=sub.plan.food.restaurant_id).order_by("pk")
    require(len(foods) == len(quantities), "Item no longer available.")
    for food in foods:
        if not restore:
            name = sub.title if food.pk == sub.plan.food_id else sub.extra["name"]
            require(eligible(food) and food.name == name, "Pack changed or unavailable. Contact customer.")
        if food.stock_quantity is not None:
            food.stock_quantity += quantities[food.pk] * (1 if restore else -1)
            require(food.stock_quantity >= 0, "Insufficient stock.")
            food.save(update_fields=["stock_quantity"])


def seller_action(sub, data, now, access):
    action = data["action"]
    day = schedule(sub, now)
    if action == "pack":
        require(sub.state == "active" and day == now.date() and str(day) == data["day"]
                and sub.pincode in pins(access), "Check delivery day and area.")
        require(now.hour >= SLOTS[sub.slot][0] - 2, "Packing opens two hours before the slot.")
        sub.next_day = day
        if sub.extra.get("day") != str(day):
            sub.extra = {}
        stock(sub)
        sub.state = "packing"
        sub.code = f"{secrets.randbelow(1000000):06d}"
        sub.attempts = 0
    elif action == "dispatch":
        require(sub.state == "packing" and day == now.date(), "Check packing and date.")
        sub.state = "out"
    elif action == "missed":
        require(sub.state in LOCKED, "No delivery in progress.")
        stock(sub, restore=True)
        sub.state = "active"
        sub.next_day = now.date() + TOMORROW
        sub.extra, sub.code = {}, ""
    elif action == "paid":
        require(sub.state == "out" and sub.attempts < 5, "Ask the customer to refresh and reset the handover code.")
        if not sub.code or not secrets.compare_digest(sub.code.encode(), str(data["code"]).encode()):
            sub.attempts += 1
            sub.save(update_fields=["attempts"])
            return views._error("Incorrect handover code.", 400)
        DailyReceipt.objects.create(subscription=sub, day=day, extra=sub.extra, advance_used=payments.credit(sub),
            sale_category=sub.sale_category, extra_category=sub.extra.get("category", ""),
            extra_sales=Decimal(sub.extra.get("amount", "0")),
            goods=sub.price + Decimal(sub.extra.get("amount", "0")), fee=sub.fee)
        sub.delivered += 1
        sub.state = "complete" if sub.delivered == sub.days else "active"
        sub.next_day = now.date() + TOMORROW
        sub.extra, sub.code = {}, ""
    else:
        raise ValueError("Invalid delivery action.")


def daily(request, seller=False):
    shop = access = None
    if seller:
        shop, error = views._restaurant_for_request(request)
        if error:
            return error
        access = DailyAccess.objects.filter(restaurant=shop, enabled=True).first()
        if not access:
            return views._error("Ask admin to enable Daily self-delivery for your shop.", 403)
    else:
        error = views._require_role(request, AccountProfile.Role.CUSTOMER)
        if error:
            return error
    now = timezone.localtime()
    if request.method == "GET":
        return dashboard(request, shop, access, now)
    try:
        data = views._json_body(request)
        if not seller and data["action"] in ("pay", "verify"):
            sub = DailySubscription.objects.get(pk=int(data["id"]), customer=request.user)
            if data["action"] == "verify":
                return payments.verify(sub)
            return payments.start_order(sub, request.user, request)
        created = None
        with transaction.atomic():
            if seller and data["action"] in ("publish", "disable"):
                save_plan(shop, data)
            elif not seller and data["action"] == "subscribe":
                require(settings.CASHFREE_ENABLED, "Online subscription payment is unavailable.")
                created = subscribe(request.user, data, now)
            else:
                rows = DailySubscription.objects.select_for_update(of=("self",)).select_related("plan__food")
                rows = rows.filter(plan__food__restaurant=shop) if seller else rows.filter(customer=request.user)
                sub = rows.get(pk=int(data["id"]))
                require(sub.revision == data["revision"], "Delivery changed. Refresh first.")
                if seller:
                    error = seller_action(sub, data, now, access)
                    if error:
                        return error
                else:
                    customer_action(sub, data, now)
                sub.revision += 1
                sub.save()
        if created:
            return payments.start_order(created, request.user, request)
        return JsonResponse({"ok": True})
    except IntegrityError:
        return views._error("Already subscribed or processed. Refresh to check.", 409)
    except ObjectDoesNotExist:
        return views._error("This plan or delivery is unavailable.", 404)
    except (KeyError, TypeError, AttributeError, InvalidOperation, OverflowError):
        return views._error("Check your details.")
    except ValueError as exc:
        return views._error(str(exc))


def seller_daily(request):
    return daily(request, seller=True)
