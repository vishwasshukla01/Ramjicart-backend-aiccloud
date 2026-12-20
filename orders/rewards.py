from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, F
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache

from .models import AccountProfile, Coupon, DailyQuiz, Redemption, RewardSettings, RewardWallet


def rules():
    return RewardSettings.objects.get_or_create(pk=1)[0]


def wallet_for(user):
    return RewardWallet.objects.select_for_update().get_or_create(user=user)[0]


def credit(inviter_id, amount):
    if amount:
        RewardWallet.objects.filter(pk=inviter_id).update(
            balance=F("balance")+amount, referral_coins=F("referral_coins")+amount)


@transaction.atomic
def register_invite(user, code):
    if not code or not isinstance(code, str) or len(code) != 12:
        return
    config = rules()
    if not config.enabled or not config.referrals_enabled:
        return
    parent = RewardWallet.objects.select_for_update().filter(
        code=code.upper(), user__is_active=True).exclude(user=user).first()
    if not parent:
        return
    phone = "".join(filter(str.isdigit, user.account_profile.phone))[-10:]
    if len(phone) != 10 or AccountProfile.objects.exclude(user=user).filter(
        role=AccountProfile.Role.CUSTOMER, phone__endswith=phone
    ).exists():
        return
    today = timezone.localdate()
    if parent.invite_day != today:
        parent.invite_day, parent.invites_today = today, 0
    if parent.invites_today >= config.daily_invites:
        return
    _, created = RewardWallet.objects.get_or_create(user=user, defaults={
        "inviter": parent, "balance": config.welcome_bonus})
    if created:
        parent.invites_today += 1
        parent.referrals += 1
        parent.save()
        credit(parent.pk, config.signup_bonus)


@transaction.atomic
def complete_order(order):
    if order.status != order.Status.COMPLETED:
        return
    wallet = RewardWallet.objects.select_for_update().filter(
        user_id=order.customer_id, inviter__isnull=False, order_done=False).first()
    if wallet:
        config = rules()
        wallet.order_done = True
        wallet.save(update_fields=["order_done"])
        if config.enabled and config.referrals_enabled and order.item_total >= config.referral_min_order:
            credit(wallet.inviter_id, config.first_order_bonus)


def available(user):
    return Coupon.objects.filter(active=True).filter(
        Q(expires=None) | Q(expires__gte=timezone.localdate())
    ).filter(Q(private=False) | Q(customers=user.account_profile)).exclude(
        pk__in=Redemption.objects.filter(order__customer=user, released=False).values("coupon_id").exclude(coupon=None)
    ).distinct()


@never_cache
@transaction.atomic
def dashboard(request):
    from .views import _require_role, _json_body, _error
    denied = _require_role(request, AccountProfile.Role.CUSTOMER)
    if denied:
        return denied
    config = rules()
    if not config.enabled:
        return _error("Rewards are paused.", 409)
    wallet = wallet_for(request.user)
    today = timezone.localdate()
    quiz = DailyQuiz.objects.filter(day=today, active=True).first()
    if wallet.last_check not in (today, today-timedelta(days=1)):
        wallet.streak = 0
    if request.method == "POST":
        try:
            data = _json_body(request)
        except ValueError as error:
            return _error(str(error))
        if data.get("action") == "check":
            if wallet.last_check == today:
                return _error("Already checked in today.", 409)
            wallet.last_check = today
            wallet.streak = wallet.streak % 7 + 1
            wallet.balance += config.weekly[wallet.streak-1]
        elif data.get("action") == "quiz":
            answer = data.get("answer")
            if not quiz or data.get("quiz") != quiz.pk or answer not in ("A","B","C"):
                return _error("Refresh to see today's quiz.")
            if wallet.last_quiz == today:
                return _error("Already answered today.", 409)
            if not wallet.last_quiz and wallet.inviter_id and config.referrals_enabled:
                credit(wallet.inviter_id, config.first_quiz_bonus)
            wallet.last_quiz = today
            wallet.quiz_correct = answer == quiz.correct
            if wallet.quiz_correct:
                wallet.balance += config.quiz_coins
        else:
            return _error("Unknown action.")
        wallet.save()
    return JsonResponse({
        "balance": wallet.balance, "weekly": config.weekly,
        "checked": wallet.last_check == today, "streak": wallet.streak,
        "quiz": {"id":quiz.pk, "question":quiz.question,
                 "options":[quiz.option_a, quiz.option_b, quiz.option_c]} if quiz else None,
        "answered": wallet.last_quiz == today,
        "correct": wallet.last_quiz == today and wallet.quiz_correct,
        "quizCoins":config.quiz_coins, "ads":config.show_ads,
        "code":wallet.code if config.referrals_enabled else "",
        "referrals":wallet.referrals, "earned":wallet.referral_coins,
        "invite":[config.signup_bonus, config.first_quiz_bonus, config.first_order_bonus,
                  config.referral_min_order, config.welcome_bonus, config.daily_invites],
        "block":config.coins_per_block, "value":config.rupees_per_block,
        "minimum":config.minimum_order, "limit":config.max_blocks,
        "offers":list(available(request.user).values("code","private","minimum_order",
                                                     "free_delivery","rupees","expires"))
    })


def discount(user, data, quote, order=None):
    code = str(data.get("coupon") or "").strip().upper()
    blocks = data.get("coinBlocks", 0)
    if type(blocks) is not int or blocks < 0 or (blocks and code):
        raise ValidationError("Choose either a coupon or coins.")
    if not code and not blocks:
        return
    wallet = wallet_for(user) if order else RewardWallet.objects.filter(user=user).first()
    config = rules()
    if not config.enabled:
        raise ValidationError("Rewards paused.")
    coupon = None
    coins = 0
    if code:
        coupon = available(user).filter(code=code).first()
        if not coupon:
            raise ValidationError("Coupon unavailable or already used.")
        minimum = coupon.minimum_order
        amount = quote["deliveryFee"] if coupon.free_delivery else Decimal(coupon.rupees)
    else:
        minimum = config.minimum_order
        coins = blocks * config.coins_per_block
        if blocks > config.max_blocks or not wallet or wallet.balance < coins:
            raise ValidationError("Check your coin balance and redemption limit.")
        amount = Decimal(blocks * config.rupees_per_block)
    if quote["itemTotal"] < minimum:
        raise ValidationError(f"Minimum item total is INR {minimum}.")
    if amount <= 0 or amount > quote["gatewayAmount"] - 1:
        raise ValidationError("This offer needs a larger online amount or a delivery order.")
    if order:
        if order.customer_total != quote["customerTotal"]-amount or data.get("coinsUsed",coins) != coins:
            raise ValidationError("Rewards changed. Review the total again.")
        if coins:
            wallet.balance -= coins
            wallet.save(update_fields=["balance"])
        Redemption.objects.create(order=order, coupon=coupon, coins=coins, amount=amount)
    else:
        quote["discount"] = amount
        quote["coinsUsed"] = coins
        for field in ("customerTotal","gatewayAmount","platformEarnings","onlinePaymentAmount"):
            quote[field] -= amount


@transaction.atomic
def release(order):
    use = Redemption.objects.select_for_update().filter(order=order,released=False).first()
    if use:
        use.released = True
        use.save(update_fields=["released"])
        if use.coins:
            RewardWallet.objects.filter(user_id=order.customer_id).update(balance=F("balance")+use.coins)
