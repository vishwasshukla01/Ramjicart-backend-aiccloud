"""WhatsApp customer sign-in. Phone ownership is distinct from a contact number."""
import json
import re
import secrets
from datetime import timedelta
from http.client import HTTPSConnection, HTTPException

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction, IntegrityError
from django.http import JsonResponse
from django.utils import timezone
from django.utils.crypto import salted_hmac, constant_time_compare

from .models import AccountProfile, PhoneChallenge, WhatsAppPolicy
from .views import _error, _firebase_identity, _json_body, _token_response

RESEND = 300
TTL = 600


def policy():
    if settings.WA_LOGIN and settings.FIREBASE_AUTH_ENABLED:
        return WhatsAppPolicy.objects.filter(pk=1, enabled=True).first()


def digest(value):
    return salted_hmac("ramjicart.whatsapp", value, algorithm="sha256").hexdigest()


def deliver(phone, code):
    param = [{"type": "text", "text": code}]
    payload = {"messaging_product": "whatsapp", "to": "91" + phone, "type": "template",
               "template": {"name": "ramjicart_login_otp", "language": {"code": settings.WA_LANGUAGE},
                            "components": [{"type": "body", "parameters": param},
                                           {"type": "button", "sub_type": "url", "index": "0", "parameters": param}]}}
    conn = HTTPSConnection("graph.facebook.com", timeout=7)
    try:
        conn.request("POST", f"/{settings.WA_VERSION}/{settings.WA_NUMBER_ID}/messages",
                     json.dumps(payload), {"Authorization": "Bearer " + settings.WA_TOKEN,
                                           "Content-Type": "application/json"})
        response = conn.getresponse()
        return response.status == 200 and bool(json.loads(response.read()).get("messages"))
    except (OSError, ValueError, HTTPException):
        return False
    finally:
        conn.close()


def send(request):
    config = policy()
    if not config:
        return _error("WhatsApp sign-in is unavailable.", 503)
    try:
        phone = str(_json_body(request).get("mobile", ""))
    except ValueError:
        return _error("Invalid request.")
    if not re.fullmatch(r"[6-9][0-9]{9}", phone):
        return _error("Enter a valid Indian mobile number.")
    key = digest(phone)
    with transaction.atomic():
        row, _ = PhoneChallenge.objects.select_for_update().get_or_create(key=key)
        now = timezone.now()
        if row.sent:
            age = (now - row.sent).total_seconds()
            if age < RESEND:
                return JsonResponse({"detail": "Use the last code or wait to resend.",
                                     "retryAfter": max(1, RESEND - int(age))}, status=429)
            if timezone.localdate(now) != timezone.localdate(row.sent):
                row.count = 0
        if row.count >= config.daily_limit:
            return _error("Daily code limit reached. Try Google sign-in.", 429)
        code = f"{secrets.randbelow(1000000):06d}"
        row.sent, row.digest = now, digest(key + code)
        row.count += 1
        row.attempts, row.verified = 0, False
        row.save()
    # Do not hold database locks during the network call.
    if not deliver(phone, code):
        PhoneChallenge.objects.filter(pk=key, sent=now).update(digest="")
        return JsonResponse({"detail": "WhatsApp unavailable. Try Google or retry in five minutes.",
                             "retryAfter": RESEND}, status=503)
    if secrets.randbelow(50) == 0:
        PhoneChallenge.objects.filter(sent__lt=now - timedelta(days=2)).delete()
    return JsonResponse({"retryAfter": RESEND})


def challenge(phone):
    row = PhoneChallenge.objects.select_for_update().filter(pk=digest(phone)).first()
    if row and row.digest and row.sent > timezone.now() - timedelta(seconds=TTL):
        return row


def allowed(profile):
    user = profile.user
    return (profile.role == "customer" and user.is_active and not user.is_staff
            and not user.is_superuser and profile.approved)


@transaction.atomic
def verify(request, data):
    phone = str(data.get("mobile", ""))
    code = str(data.get("otp", ""))
    if not policy() or not re.fullmatch(r"[6-9][0-9]{9}", phone):
        return _error("WhatsApp login unavailable.", 403)
    row = challenge(phone)
    if not row or row.verified:
        return _error("Code expired or used. Request another code.", 400)
    if not constant_time_compare(row.digest, digest(row.key + code)):
        row.attempts += 1
        if row.attempts >= 5:
            row.digest = ""
        row.save()
        return _error("Too many attempts. Request another code." if not row.digest else "Incorrect code.")
    profile = AccountProfile.objects.select_related("user").filter(verified_mobile=phone).first()
    row.digest = ""
    if profile:
        row.save()
        selected = str(data.get("googleEmail") or "").strip().lower()
        if selected and selected != profile.user.email.lower():
            return _error("This number belongs to another account. Restart with the linked account.", 403)
        if not allowed(profile) or profile.phone != phone:
            return _error("Use your existing sign-in method.", 403)
        return _token_response(request, profile.user, profile)
    ticket = secrets.token_urlsafe(32)
    row.digest, row.verified = digest(row.key + ticket), True
    row.save()
    return JsonResponse({"ticket": ticket})


def register(request, data):
    phone = str(data.get("mobile", ""))
    name = str(data.get("fullname") or "").strip()
    if not re.fullmatch(r"[6-9][0-9]{9}", phone) or not 1 <= len(name) <= 150:
        return _error("Enter your name and mobile number.")
    if data.get("terms") is not True:
        return _error("Accept the terms to continue.")
    identity, error = _firebase_identity(data, require_verified=True)
    if error:
        return error
    email = identity["email"]
    if identity.get("provider") != "google.com" or not email.endswith("@gmail.com") or len(email) > 150:
        return _error("Choose a verified Gmail account.", 403)
    conflict = _error("Account details do not match. Use your original login or contact support.", 409)
    try:
        with transaction.atomic():
            row = challenge(phone)
            if not row or not row.verified or not constant_time_compare(
                    row.digest, digest(row.key + str(data.get("ticket", "")))):
                return _error("Verify your WhatsApp number again.", 403)
            # A legacy contact number alone must never grant access.
            profiles = list(AccountProfile.objects.select_for_update().select_related("user")
                            .filter(phone__in=[phone, "+91" + phone, "91" + phone, "0" + phone])[:2])
            if profiles:
                profile = profiles[0]
                if (len(profiles) != 1 or not allowed(profile) or profile.verified_mobile
                        or profile.user.email.lower() != email
                        or profile.firebase_uid not in (None, "", identity["uid"])):
                    return conflict
                profile.firebase_uid = identity["uid"]
                profile.phone = profile.verified_mobile = phone
                profile.save(update_fields=["firebase_uid", "phone", "verified_mobile"])
            else:
                users = get_user_model().objects
                if users.filter(email__iexact=email).exists():
                    return conflict
                user = users.create_user(username=email, email=email, first_name=name)
                profile = AccountProfile.objects.create(user=user, role="customer", phone=phone,
                    verified_mobile=phone, firebase_uid=identity["uid"])
                from .rewards import register_invite
                register_invite(user, data.get("referral"))
            row.digest = ""
            row.save()
            return _token_response(request, profile.user, profile)
    except IntegrityError:
        return conflict
