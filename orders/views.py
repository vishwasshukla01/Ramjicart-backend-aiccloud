import base64
import csv
import hashlib
import hmac
import json
import logging
import math
import secrets
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from django.conf import settings
from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.core.validators import URLValidator
from django.db import transaction
from django.db import IntegrityError
from django.db.models import Count, F, Q, Sum, Case, When, Value, Avg
from django.db.models.functions import Lower, Cast, Substr
from django.db.models import CharField
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.http.multipartparser import MultiPartParser
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from rest_framework_simplejwt.exceptions import TokenError
from ramjicart.browser import REFRESH, browser_tokens
from rest_framework_simplejwt.tokens import RefreshToken
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.http import require_GET, require_http_methods, require_POST
import qrcode

from .dispatch import (
    LIVE_LOCATION_MAX_AGE, distance_km as _distance_km,
    latest_delivery_location as _latest_delivery_location,
)
from .inventory import (
    deduct_locked_stock, fail_pending_payment as _fail_pending_payment,
    restore_order_stock as _restore_order_stock,
)
from .catalog_cache import catalog_cache
from .image_utils import compress_upload
from .models import (
    Category,
    DailyOrderSequence,
    DeliverySpeedOption,
    Food,
    FoodImage,
    Order,
    OrderItem,
    PricingSettings,
    Restaurant,
)
from .models import AccountProfile
from .pricing import money, quote_order


MAX_ORDER_ITEM_QUANTITY = 99
logger = logging.getLogger(__name__)
@require_GET
def customer_restaurant_detail(request, restaurant_id):
    restaurant = get_object_or_404(Restaurant, id=restaurant_id, approved=True)
    return JsonResponse({
        "id": restaurant.id,
        "name": restaurant.name,
        "address": restaurant.address,
        "city": restaurant.city,
        "pincode": restaurant.pincode,
        "rating": float(restaurant.rating) if restaurant.rating is not None else 4.2,
        "deliveryTime": restaurant.delivery_time or "30–45 min",
        "acceptingOrders": restaurant.accepts_orders_now(),
        "logo": _restaurant_logo_url(restaurant),
    })
def _account_profile(request):
    if not request.user.is_authenticated:
        return None
    try:
        return request.user.account_profile
    except AccountProfile.DoesNotExist:
        return None


def _profile_is_approved(profile):
    if not profile.approved:
        return False
    if profile.role == AccountProfile.Role.RESTAURANT:
        try:
            return profile.user.restaurant.approved
        except Restaurant.DoesNotExist:
            return False
    return True


def _require_role(request, *roles):
    if not request.user.is_authenticated:
        return _error("Please log in first.", 401)
    profile = _account_profile(request)
    if profile is None or profile.role not in roles:
        return _error("Your account is not allowed to perform this action.", 403)
    if profile.role != AccountProfile.Role.CUSTOMER and not _profile_is_approved(profile):
        return _error("Your account is waiting for administrator approval.", 403)
    return None


def _role_redirect(profile):
    if profile.role == AccountProfile.Role.RESTAURANT:
        return "/resturenthomepage.html"
    if profile.role == AccountProfile.Role.DELIVERY_PARTNER:
        return "/resturentdeliverypage.html"
    return "/"


def _json_body(request):
    try:
        value = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ValueError("Request body must be valid JSON.")
    if not isinstance(value, dict):
        raise ValueError("Request body must be a JSON object.")
    return value


def _error(message, status=400):
    return JsonResponse({"detail": str(message)}, status=status)


def _token_response(request, user, profile, **extra):
    refresh = RefreshToken.for_user(user)
    return browser_tokens(request,
        {
            "accessToken": str(refresh.access_token),
            "refreshToken": str(refresh),
            "tokenType": "Bearer",
            "role": profile.role,
            "redirect": _role_redirect(profile),
            **extra,
        }
    )


class CashfreeAPIError(RuntimeError):
    def __init__(self, message, status_code):
        super().__init__(message)
        self.status_code = status_code


@require_GET
def public_client_config(_request):
    from .turnstile import public_settings
    from .whatsapp import policy
    from . import ad_media
    from .models import RamjicartBanner
    banners = {}
    if "ads" not in website_state(_request)["pausedFeatures"]:
        for banner in RamjicartBanner.objects.all():
            if not banner.enabled:
                banners[banner.position] = False
            elif banner.media_files:
                banners[banner.position] = {"mediaKind": banner.kind, "media": ad_media.urls(_request, banner)}
    response = JsonResponse(
        {
            "googleMapsApiKey": settings.GOOGLE_MAPS_API_KEY,
            "googleMapsMapId": settings.GOOGLE_MAPS_MAP_ID,
            **website_state(_request),
            "ramjiBanners": banners,
            "whatsappLogin": "whatsapp" not in website_state(_request)["pausedFeatures"] and bool(policy()),
            "turnstile": public_settings(),
            "firebaseEnabled": settings.FIREBASE_AUTH_ENABLED,
            "pushKey": settings.FIREBASE_VAPID_PUBLIC_KEY if settings.NOTIFICATIONS_PUSH_ENABLED else "",
            "firebaseSdkVersion": settings.FIREBASE_JS_SDK_VERSION,
            "firebase": (
                settings.FIREBASE_WEB_CONFIG
                if settings.FIREBASE_AUTH_ENABLED or settings.NOTIFICATIONS_PUSH_ENABLED
                else None
            ),
            "deliveryDispatchRadiusKm": settings.DELIVERY_DISPATCH_RADIUS_KM,
            "cashfreeEnabled": settings.CASHFREE_ENABLED and "payment" not in website_state(_request)["pausedFeatures"],
            "cashfreeMode": settings.CASHFREE_ENVIRONMENT,
        }
    )
    response["Cache-Control"] = "no-store"
    return response


def _cashfree_api(method, path, payload=None):
    if not settings.CASHFREE_ENABLED:
        raise RuntimeError("Cashfree payments are not enabled.")
    base_url = (
        "https://sandbox.cashfree.com/pg"
        if settings.CASHFREE_ENVIRONMENT == "sandbox"
        else "https://api.cashfree.com/pg"
    )
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    api_request = Request(
        base_url + path,
        data=body,
        method=method,
        headers={
            "x-client-id": settings.CASHFREE_APP_ID,
            "x-client-secret": settings.CASHFREE_SECRET_KEY,
            "x-api-version": settings.CASHFREE_API_VERSION,
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
    )
    try:
        with urlopen(api_request, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        logger.warning("Cashfree API returned HTTP %s: %s", error.code, detail[:1000])
        raise CashfreeAPIError("Cashfree could not start or verify this payment.", error.code) from error
    except (URLError, TimeoutError, json.JSONDecodeError) as error:
        logger.exception("Cashfree API request failed")
        raise RuntimeError("Cashfree is temporarily unavailable. Please try again.") from error


def _mark_cashfree_order_paid(order_id, payment_id, amount, currency="INR"):
    try:
        order = Order.objects.get(cashfree_order_id=order_id)
        paid_amount = Decimal(str(amount)).quantize(Decimal("0.01"))
    except (Order.DoesNotExist, InvalidOperation, TypeError, ValueError):
        return False
    if currency != "INR" or paid_amount != order.gateway_amount:
        logger.warning("Cashfree amount/currency mismatch for order %s", order_id)
        return False
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        if order.gateway_payment_status == "success":
            if order.status in (Order.Status.CANCELLED, Order.Status.PAYMENT_FAILED):
                return "refunded" if order.refund_status == "success" else "refund"
            return "paid"
        if order.status in {Order.Status.PLACED, Order.Status.PAID}:
            return "paid" if order.gateway_payment_status == "success" else False
        if order.status not in {
            Order.Status.PAYMENT_PENDING,
            Order.Status.PAYMENT_FAILED,
            Order.Status.CANCELLED,
        }:
            return False
        order.gateway_payment_status = "success"
        order.cashfree_payment_id = str(payment_id or "")[:80]
        order.paid_at = timezone.now()
        late_payment = order.status in {
            Order.Status.PAYMENT_FAILED,
            Order.Status.CANCELLED,
        }
        if late_payment:
            order.refund_status = "pending"
        if not late_payment:
            order.status = Order.Status.PLACED
        order.save(
            update_fields=[
                "status",
                "gateway_payment_status",
                "cashfree_payment_id",
                "refund_status",
                "paid_at",
            ]
        )
    return "refund" if late_payment else "paid"


def _firebase_identity(data, require_verified):
    if not settings.FIREBASE_AUTH_ENABLED:
        return None, _error("Firebase sign-in is not enabled on this server.", 503)
    token = str(data.get("firebaseIdToken", "")).strip()
    if not token:
        return None, _error("Firebase sign-in token is required.", 401)
    if not settings.FIREBASE_SERVICE_ACCOUNT_FILE and not settings.FIREBASE_SERVICE_ACCOUNT_JSON:
        return None, _error("Firebase server credentials are not configured.", 503)
    try:
        import firebase_admin
        from firebase_admin import auth as firebase_auth
        from firebase_admin import credentials

        try:
            firebase_app = firebase_admin.get_app()
        except ValueError:
            if settings.FIREBASE_SERVICE_ACCOUNT_JSON:
                credential_data = json.loads(settings.FIREBASE_SERVICE_ACCOUNT_JSON)
                firebase_credential = credentials.Certificate(credential_data)
            else:
                firebase_credential = credentials.Certificate(
                    settings.FIREBASE_SERVICE_ACCOUNT_FILE
                )
            firebase_app = firebase_admin.initialize_app(firebase_credential)

        claims = firebase_auth.verify_id_token(
            token,
            check_revoked=True,
            app=firebase_app,
        )
    except ImportError:
        logger.error("Firebase Admin SDK is not installed.")
        return None, _error("Firebase authentication is unavailable on this server.", 503)
    except Exception:
        logger.exception("Firebase ID-token verification failed.")
        return None, _error("Firebase sign-in could not be verified.", 401)

    email = str(claims.get("email", "")).strip().lower()
    if not claims.get("uid") or not email:
        return None, _error("Firebase account is missing a verified email.", 401)
    if require_verified and not claims.get("email_verified"):
        return None, _error("Verify your email before signing in.", 403)
    return {"uid": claims["uid"], "email": email, "provider": claims.get("firebase", {}).get("sign_in_provider")}, None


def _food_image_url(food, request=None):
    image_url = food.image_file.url if food.image_file else food.image
    if image_url and request is not None and food.image_file:
        return request.build_absolute_uri(image_url)
    return image_url or ""


def _food_images_payload(food, request=None):
    images = list(food.images.all())
    if images:
        payload = [
            {
                "id": image.id,
                "url": request.build_absolute_uri(image.image_file.url)
                if request is not None
                else image.image_file.url,
            }
            for image in images
        ]
        if food.image and all(image["url"] != food.image for image in payload):
            payload.append({"id": "legacy", "url": food.image})
        return payload
    image_url = _food_image_url(food, request)
    return [{"id": "legacy", "url": image_url}] if image_url else []


def _discovery_context(request):
    latitude, longitude = _coordinates_from_data(request.GET)
    city = request.GET.get("city", "").strip()
    pincode = request.GET.get("pincode", "").strip()
    if pincode and (not pincode.isdigit() or len(pincode) != 6):
        raise ValueError("Enter a valid 6-digit pincode.")
    if len(city) > 100:
        raise ValueError("City must be 100 characters or fewer.")
    if latitude is not None:
        return {"latitude": latitude, "longitude": longitude, "city": "", "pincode": ""}
    return None


def _location_contract_requested(request):
    if request.GET.get("v") == "2":
        return True
    return any(
        request.GET.get(key, "").strip()
        for key in ("latitude", "longitude", "city", "pincode")
    )


def _nearby_restaurants(request, location, *, for_menu=False):
    in_stock = Food.objects.filter(available=True).filter(
        Q(stock_quantity__isnull=True) | Q(stock_quantity__gt=0)
    )
    restaurants = Restaurant.objects.filter(
        approved=True,
        id__in=_accepting_restaurant_ids(),
        pk__in=in_stock.values("restaurant_id"),
    )
    if for_menu:
        restaurants = restaurants.only("id", "name", "latitude", "longitude")
    elif "page" in request.GET:
        fields = ["id", "name", "latitude", "longitude", "rating", "created_at",
                  "market", "nearby_landmark", "city", "pincode"]
        if request.GET.get("shopSearch"):
            fields.append("address")
        restaurants = restaurants.only(*fields)
    distances = {}
    if location["latitude"] is not None:
        latitude = location["latitude"]
        longitude = location["longitude"]
        radius = settings.CUSTOMER_DISCOVERY_RADIUS_KM
        latitude_delta = radius / 111.0
        latitude_min = max(-90, float(latitude) - latitude_delta)
        latitude_max = min(90, float(latitude) + latitude_delta)
        longitude_delta = None
        cosine = math.cos(math.radians(float(latitude)))
        if abs(cosine) > 0.000001:
            longitude_delta = min(180, radius / (111.0 * abs(cosine)))
        restaurants = restaurants.filter(
            latitude__isnull=False,
            longitude__isnull=False,
            latitude__range=(latitude_min, latitude_max),
        )
        if longitude_delta is not None and longitude_delta < 180:
            longitude_min = float(longitude) - longitude_delta
            longitude_max = float(longitude) + longitude_delta
            if longitude_min < -180:
                restaurants = restaurants.filter(
                    Q(longitude__gte=longitude_min + 360)
                    | Q(longitude__lte=longitude_max)
                )
            elif longitude_max > 180:
                restaurants = restaurants.filter(
                    Q(longitude__gte=longitude_min)
                    | Q(longitude__lte=longitude_max - 360)
                )
            else:
                restaurants = restaurants.filter(
                    longitude__range=(longitude_min, longitude_max)
                )
        nearby = []
        for restaurant in restaurants:
            distance = _distance_km(
                latitude, longitude, restaurant.latitude, restaurant.longitude
            )
            if distance <= radius:
                distances[restaurant.id] = distance
                nearby.append(restaurant)
        nearby.sort(key=lambda restaurant: (distances[restaurant.id], restaurant.name.casefold()))
        return nearby, distances

    location_filter = Q()
    if location["city"]:
        location_filter |= Q(city__iexact=location["city"])
    if location["pincode"]:
        location_filter |= Q(pincode=location["pincode"])
    restaurants = restaurants.filter(location_filter)
    restaurant_list = list(restaurants)
    restaurant_list.sort(key=lambda restaurant: restaurant.name.casefold())
    return restaurant_list, distances


def _firebase_registration_identity(data):
    identity, error = _firebase_identity(data, require_verified=False)
    if error:
        return None, error
    supplied_email = str(data.get("email", "")).strip().lower()
    if supplied_email != identity["email"]:
        return None, _error("Firebase email does not match the registration email.", 403)
    return identity, None


def _login_firebase_user(request, identity, expected_role=""):
    user_model = get_user_model()
    profile = AccountProfile.objects.select_related("user").filter(
        firebase_uid=identity["uid"]
    ).first()
    if profile is None:
        user = user_model.objects.filter(email__iexact=identity["email"]).first()
        if user is None:
            return _error("No account is registered for this Firebase email.", 404)
        profile = _account_profile_for_user(user)
        if profile is None:
            return _error("This account is not configured. Contact support.", 403)
        if profile.firebase_uid and profile.firebase_uid != identity["uid"]:
            return _error("This email is linked to a different Firebase account.", 403)
        profile.firebase_uid = identity["uid"]
        profile.save(update_fields=["firebase_uid"])
    else:
        user = profile.user

    if profile.user.email.lower() != identity["email"]:
        return _error("Firebase email does not match the registered account.", 403)
    if expected_role and profile.role != expected_role:
        return _error("This account cannot sign in from this page.", 403)
    if profile.role != AccountProfile.Role.CUSTOMER and not _profile_is_approved(profile):
        return _error(
            "Your account is waiting for administrator approval before login.",
            403,
        )
    return _token_response(request, user, profile, message="Login successful.")


def _coordinates_from_data(data):
    raw_latitude = data.get("latitude")
    raw_longitude = data.get("longitude")
    if raw_latitude in (None, "") and raw_longitude in (None, ""):
        return None, None
    if raw_latitude in (None, "") or raw_longitude in (None, ""):
        raise ValueError("Provide both latitude and longitude coordinates.")
    try:
        latitude = Decimal(str(raw_latitude))
        longitude = Decimal(str(raw_longitude))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("Provide valid latitude and longitude coordinates.")
    if (
        not latitude.is_finite()
        or not longitude.is_finite()
        or not Decimal("-90") <= latitude <= Decimal("90")
        or not Decimal("-180") <= longitude <= Decimal("180")
    ):
        raise ValueError("Coordinates are outside valid ranges.")
    return latitude.quantize(Decimal("0.000001")), longitude.quantize(
        Decimal("0.000001")
    )


def _grocery_options(food):
    return food.variants or []


def _order_summary(items):
    item_total = money(
        sum((item[-1] * item[1] for item in items), Decimal("0"))
    )
    restaurant_ids = {item[0].restaurant_id for item in items}
    restaurant = (
        items[0][0].restaurant
        if len(restaurant_ids) == 1
        else None
    )
    return item_total, restaurant


@csrf_protect
@require_POST
def auth_register(request):
    try:
        data = _json_body(request)
    except ValueError as error:
        return _error(str(error))
    from . import whatsapp
    if whatsapp.policy():
        return whatsapp.register(request, data)
    name = str(data.get("fullname", "")).strip()
    email = str(data.get("email", "")).strip().lower()
    phone = str(data.get("mobile", "")).strip()
    password = str(data.get("password", ""))
    if not name or len(name) > 150 or not phone or len(phone) > 30:
        return _error("Enter a valid name and phone number.")
    try:
        validate_email(email)
    except ValidationError:
        return _error("Enter a valid email address.")
    if len(email) > 150:
        return _error("Email address must be 150 characters or fewer.")
    firebase_identity = None
    if settings.FIREBASE_AUTH_ENABLED:
        firebase_identity, error = _firebase_registration_identity(data)
        if error:
            return error
    if get_user_model().objects.filter(email__iexact=email).exists():
        return _error("An account with this email already exists.", 409)
    user = get_user_model()(username=email, email=email, first_name=name)
    if not firebase_identity:
        try:
            validate_password(password, user=user)
        except ValidationError as error:
            return _error(" ".join(error.messages))
    with transaction.atomic():
        if firebase_identity:
            user.set_unusable_password()
        else:
            user.set_password(password)
        user.save()
        profile = AccountProfile.objects.create(
            user=user,
            role=AccountProfile.Role.CUSTOMER,
            phone=phone,
            firebase_uid=firebase_identity["uid"] if firebase_identity else None,
        )
        from .rewards import register_invite
        register_invite(user, data.get("referral"))
    if firebase_identity and data.get("loginImmediately") is True:
        response = _token_response(request, user, profile, message="Registration successful.")
        response.status_code = 201
        return response
    return JsonResponse(
        {
            "message": "Registration successful. Please log in.",
            "redirect": "/login.html",
        },
        status=201,
    )


@csrf_protect
@require_POST
def restaurant_register(request):
    try:
        data = _json_body(request)
    except ValueError as error:
        return _error(str(error))
    name = str(data.get("restaurantName", "")).strip()
    owner_name = str(data.get("ownerName", "")).strip()
    email = str(data.get("email", "")).strip().lower()
    phone = str(data.get("phone", "")).strip()
    address = str(data.get("address", "")).strip()
    nearby_landmark = str(data.get("nearbyLandmark", "")).strip()
    market = str(data.get("market", "")).strip()
    city = str(data.get("city", "")).strip()
    pincode = str(data.get("pincode", "")).strip()
    password = str(data.get("password", ""))
    try:
        latitude, longitude = _coordinates_from_data(data)
    except ValueError as error:
        return _error(str(error))
    if (
        not name
        or len(name) > 160
        or not owner_name
        or not phone
        or not address
        or not city
        or not pincode
    ):
        return _error("Complete all restaurant, address, city, PIN code, and owner details.")
    if len(phone) > 30 or len(address) > 2000:
        return _error("Restaurant details are too long.")
    if len(city) > 100 or len(nearby_landmark) > 160 or len(market) > 160:
        return _error("Restaurant location details are too long.")
    if len(pincode) != 6 or not pincode.isdigit():
        return _error("Enter a valid 6-digit restaurant PIN code.")
    try:
        validate_email(email)
    except ValidationError:
        return _error("Enter a valid email address.")
    if len(email) > 150:
        return _error("Email address must be 150 characters or fewer.")
    firebase_identity = None
    if settings.FIREBASE_AUTH_ENABLED:
        firebase_identity, error = _firebase_registration_identity(data)
        if error:
            return error
    if get_user_model().objects.filter(email__iexact=email).exists():
        return _error("An account with this email already exists.", 409)
    user = get_user_model()(username=email, email=email, first_name=owner_name)
    if not firebase_identity:
        try:
            validate_password(password, user=user)
        except ValidationError as error:
            return _error(" ".join(error.messages))
    with transaction.atomic():
        if firebase_identity:
            user.set_unusable_password()
        else:
            user.set_password(password)
        user.save()
        AccountProfile.objects.create(
            user=user,
            role=AccountProfile.Role.RESTAURANT,
            phone=phone,
            firebase_uid=firebase_identity["uid"] if firebase_identity else None,
            approved=False,
        )
        Restaurant.objects.create(
            owner=user,
            name=name,
            owner_name=owner_name,
            email=email,
            phone=phone,
            address=address,
            nearby_landmark=nearby_landmark,
            market=market,
            city=city,
            pincode=pincode,
            latitude=latitude,
            longitude=longitude,
            approved=False,
        )
    return JsonResponse(
        {
            "message": (
                "Restaurant registration submitted and is waiting for admin "
                "approval. Your partnership certificate will be available "
                "after approval."
            ),
            "redirect": "/resturentloginpage.html",
        },
        status=201,
    )


@csrf_protect
@require_POST
def delivery_register(request):
    try:
        data = _json_body(request)
    except ValueError as error:
        return _error(str(error))
    name = str(data.get("name", "")).strip()
    email = str(data.get("email", "")).strip().lower()
    phone = str(data.get("phone", "")).strip()
    password = str(data.get("password", ""))
    if not name or len(name) > 150 or not phone or len(phone) > 30:
        return _error("Enter a valid name and phone number.")
    try:
        validate_email(email)
    except ValidationError:
        return _error("Enter a valid email address.")
    if len(email) > 150:
        return _error("Email address must be 150 characters or fewer.")
    firebase_identity = None
    if settings.FIREBASE_AUTH_ENABLED:
        firebase_identity, error = _firebase_registration_identity(data)
        if error:
            return error
    if get_user_model().objects.filter(email__iexact=email).exists():
        return _error("An account with this email already exists.", 409)
    user = get_user_model()(username=email, email=email, first_name=name)
    if not firebase_identity:
        try:
            validate_password(password, user=user)
        except ValidationError as error:
            return _error(" ".join(error.messages))
    with transaction.atomic():
        if firebase_identity:
            user.set_unusable_password()
        else:
            user.set_password(password)
        user.save()
        AccountProfile.objects.create(
            user=user,
            role=AccountProfile.Role.DELIVERY_PARTNER,
            phone=phone,
            firebase_uid=firebase_identity["uid"] if firebase_identity else None,
            approved=False,
        )
    return JsonResponse(
        {
            "message": "Delivery partner account created. Admin approval is required before accepting orders.",
            "redirect": "/resturentloginpage.html",
        },
        status=201,
    )


CERTIFICATE_ISSUER = "Ramjicart   |   Udyam: UDYAM-UP-16-0053221   |   FSSAI Registration (Retailer): 22726203000516"


def _partner_qr(restaurant):
    from urllib.parse import urlencode

    url = "https://ramjicart.in/certificate_verification.html?" + urlencode(
        {"registrationNumber": restaurant.registration_number}
    )
    buffer = BytesIO()
    qrcode.make(url, box_size=8, border=4).save(buffer, format="PNG")
    buffer.seek(0)
    return buffer


def _partner_details(restaurant):
    return [
        {"label": label, "value": " ".join(value.split())}
        for label, value in (
            ("Restaurant owner", restaurant.owner_name),
            ("Restaurant address", restaurant.address),
            ("Restaurant FSSAI", restaurant.fssai_number),
        ) if value.strip()
    ]


@require_GET
def restaurant_certificate(request):
    restaurant, error = _restaurant_for_request(request)
    if error:
        return error
    if restaurant.certificate_issued_at is None:
        return _error("Your certificate will be available after admin approval.", 403)

    verification_url = request.build_absolute_uri(
        reverse(
            "verify-certificate",
            kwargs={"registration_number": restaurant.registration_number},
        )
    )
    return JsonResponse(
        {
            "restaurantName": restaurant.name,
            "partnerDetails": _partner_details(restaurant),
            "qrPng": base64.b64encode(_partner_qr(restaurant).getvalue()).decode("ascii"),
            "issuerDetails": CERTIFICATE_ISSUER,
            "registrationNumber": restaurant.registration_number,
            "issuedOn": timezone.localtime(
                restaurant.certificate_issued_at
            ).date().isoformat(),
            "verificationUrl": verification_url,
            "downloadUrl": request.build_absolute_uri(
                reverse("restaurant-certificate-download")
            ),
        }
    )


@require_GET
def restaurant_certificate_download(request):
    restaurant, error = _restaurant_for_request(request)
    if error:
        return error
    if restaurant.certificate_issued_at is None:
        return _error("Your certificate will be available after admin approval.", 403)

    try:
        from reportlab.lib.colors import HexColor
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib.utils import ImageReader
        from reportlab.pdfbase.pdfmetrics import stringWidth
        from reportlab.pdfgen import canvas
    except ImportError:
        return _error("Certificate PDF download is temporarily unavailable.", 503)

    pdf_buffer = BytesIO()
    page_width, page_height = landscape(A4)
    pdf = canvas.Canvas(pdf_buffer, pagesize=(page_width, page_height), pageCompression=1)
    pdf.setTitle(f"Ramjicart Partnership Certificate - {restaurant.name}")
    pdf.setAuthor("Ramjicart")

    navy = HexColor("#10233f")
    orange = HexColor("#f36b21")
    cyan = HexColor("#42b9ed")
    muted = HexColor("#718096")
    left, bottom = 22, 22
    frame_width, frame_height = page_width - 44, page_height - 44
    pdf.setFillColor(HexColor("#fffdf9"))
    pdf.rect(left, bottom, frame_width, frame_height, stroke=0, fill=1)
    pdf.setStrokeColor(navy)
    pdf.setLineWidth(3)
    pdf.rect(left, bottom, frame_width, frame_height, stroke=1, fill=0)
    pdf.setStrokeColor(orange)
    pdf.setLineWidth(0.8)
    pdf.rect(left + 9, bottom + 9, frame_width - 18, frame_height - 18, stroke=1, fill=0)

    static_dir = settings.BASE_DIR / "static" / "admin-assets"
    logo_path = static_dir / "logo (2).png"
    photo_path = static_dir / "headshot_with_R_logo_icon.png"
    signature_path = static_dir / "WhatsApp_Image_2026-10-21_at_9.07.20_PM-removebg-preview.png"

    pdf.saveState()
    pdf.translate(0, -9)
    brand_x = page_width / 2 - 91
    pdf.drawImage(ImageReader(str(logo_path)), brand_x, page_height - 76, 46, 46, preserveAspectRatio=True, anchor="c", mask="auto")
    pdf.setFillColor(navy)
    pdf.setFont("Helvetica-Bold", 20)
    pdf.drawString(brand_x + 56, page_height - 52, "RAMJICART")
    pdf.setFillColor(orange)
    pdf.setFont("Helvetica-Bold", 8)
    pdf.drawString(brand_x + 56, page_height - 66, "FOOD & GROCERY")
    pdf.restoreState()

    pdf.setFillColor(navy)
    pdf.setFont("Times-Bold", 28)
    pdf.drawCentredString(page_width / 2, page_height - 112, "Certificate of Authorized Partnership")
    pdf.setFillColor(orange)
    pdf.setFont("Helvetica-Bold", 9)
    pdf.drawCentredString(page_width / 2, page_height - 130, "R E S T A U R A N T   P A R T N E R   C E R T I F I C A T E")

    pdf.setFillColor(muted)
    pdf.setFont("Helvetica", 11)
    pdf.drawCentredString(page_width / 2, page_height - 164, "This is to certify that")
    name = str(restaurant.name).encode("cp1252", "replace").decode("cp1252")
    name_size = 27
    while name_size > 6 and stringWidth(name, "Times-Bold", name_size) > page_width - 160:
        name_size -= 1
    pdf.setFillColor(orange)
    pdf.setFont("Times-Bold", name_size)
    pdf.drawCentredString(page_width / 2, page_height - 196, name)

    paragraph = (
        "is an approved restaurant partner on the Ramjicart platform."
    )
    words, line, lines = paragraph.split(), "", []
    for word in words:
        candidate = f"{line} {word}".strip()
        if stringWidth(candidate, "Helvetica", 11) > page_width - 190 and line:
            lines.append(line)
            line = word
        else:
            line = candidate
    if line:
        lines.append(line)
    pdf.setFillColor(navy)
    pdf.setFont("Helvetica", 11)
    for index, paragraph_line in enumerate(lines[:3]):
        pdf.drawCentredString(page_width / 2, page_height - 220 - index * 16, paragraph_line)

    issued_on = timezone.localtime(restaurant.certificate_issued_at).date()
    detail_y, detail_h, detail_w = page_height - 310, 52, (page_width - 168) / 2
    for x, label, value, accent in (
        (74, "RAMJICART PARTNER ID", restaurant.registration_number, orange),
        (page_width - 74 - detail_w, "DATE OF ISSUE", f"{issued_on.day} {issued_on:%B %Y}", cyan),
    ):
        pdf.setFillColor(HexColor("#ffffff"))
        pdf.setStrokeColor(HexColor("#d8e0e9"))
        pdf.roundRect(x, detail_y, detail_w, detail_h, 4, stroke=1, fill=1)
        pdf.setFillColor(accent)
        pdf.rect(x, detail_y, 5, detail_h, stroke=0, fill=1)
        pdf.setFillColor(muted)
        pdf.setFont("Helvetica-Bold", 8)
        pdf.drawString(x + 16, detail_y + 33, label)
        pdf.setFillColor(navy)
        pdf.setFont("Helvetica-Bold", 13)
        display_value = str(value).encode("cp1252", "replace").decode("cp1252")
        pdf.drawString(x + 16, detail_y + 14, display_value)

    pdf.setFillColor(HexColor("#f0f4f8"))
    details = _partner_details(restaurant)
    pdf.roundRect(74, 195, page_width - 148, 78, 7, stroke=0, fill=1)
    for i, detail in enumerate(details):
        y = 230 + (len(details) - 1) * 11 - 22 * i
        pdf.setFillColor(navy)
        pdf.setFont("Helvetica-Bold", 10)
        pdf.drawString(88, y, detail["label"])
        value = detail["value"]
        size = 11
        while size > 8 and stringWidth(value, "Helvetica", size) > 530:
            size -= 1
        if stringWidth(value, "Helvetica", size) > 530:
            from reportlab.lib.utils import simpleSplit
            parts = simpleSplit(value, "Helvetica", size, 530)
            if len(parts) > 2:
                parts[1] = parts[1][:-4] + "..."
        else:
            parts = [value]
        pdf.setFont("Helvetica", size)
        for j, part in enumerate(parts[:2]):
            pdf.drawString(216, y - j * 9, part)

    photo_x, photo_y, photo_size = 75, 81, 82
    photo = ImageReader(str(photo_path))
    width, height = photo.getSize()
    scale = photo_size / min(width, height)
    width, height = width * scale, height * scale
    pdf.saveState()
    photo_clip = pdf.beginPath()
    photo_clip.ellipse(photo_x, photo_y, photo_size, photo_size)
    pdf.clipPath(photo_clip, stroke=0, fill=0)
    pdf.drawImage(photo, photo_x + (photo_size - width) / 2,
                  photo_y + (photo_size - height) * .96, width, height, mask="auto")
    pdf.restoreState()
    pdf.setStrokeColor(orange)
    pdf.setLineWidth(2)
    pdf.circle(photo_x + photo_size / 2, photo_y + photo_size / 2, photo_size / 2, stroke=1, fill=0)

    # The original signature runs vertically within a transparent canvas.
    from PIL import Image
    signature_x = 171
    with Image.open(signature_path) as image:
        bounds = image.convert("RGBA").getchannel("A").getbbox()
        if bounds:
            x0, y0, x1, y1 = bounds
            scale = min(126 / (y1 - y0), 43 / (x1 - x0))
            pdf.saveState()
            pdf.translate(signature_x + 71, 131)
            pdf.rotate(90)
            pdf.scale(scale, scale)
            pdf.drawImage(ImageReader(image), -(x0 + x1) / 2, (y0 + y1) / 2 - image.height,
                          image.width, image.height, mask="auto")
            pdf.restoreState()
    pdf.setStrokeColor(navy)
    pdf.setLineWidth(0.8)
    pdf.line(signature_x, 102, signature_x + 142, 102)
    pdf.setFillColor(navy)
    pdf.setFont("Helvetica-Bold", 12)
    pdf.drawString(signature_x, 85, "Vishal Shukla")
    pdf.setFillColor(muted)
    pdf.setFont("Helvetica-Bold", 7)
    pdf.drawString(signature_x, 73, "CHIEF EXECUTIVE OFFICER - RAMJICART")

    badge_x, badge_y = page_width / 2, 116
    pdf.setFillColor(navy)
    pdf.setStrokeColor(orange)
    pdf.setLineWidth(5)
    pdf.circle(badge_x, badge_y, 37, stroke=1, fill=1)
    pdf.setStrokeColor(HexColor("#42c4f5"))
    pdf.setLineWidth(4)
    pdf.line(badge_x - 17, badge_y - 1, badge_x - 5, badge_y - 13)
    pdf.line(badge_x - 5, badge_y - 13, badge_x + 19, badge_y + 15)
    pdf.setFillColor(orange)
    pdf.setFont("Helvetica-Bold", 8)
    pdf.drawCentredString(badge_x, badge_y - 53, "RAMJICART PARTNER")
    pdf.setFillColor(navy)
    pdf.setFont("Helvetica-Bold", 7)
    pdf.drawCentredString(badge_x, badge_y + 20, "RAMJICART")

    qr_buffer = _partner_qr(restaurant)
    qr_size, qr_x, qr_y = 90, page_width - 178, 91
    pdf.drawImage(ImageReader(qr_buffer), qr_x, qr_y, qr_size, qr_size, preserveAspectRatio=True, anchor="c")
    pdf.setFillColor(navy)
    pdf.setFont("Helvetica-Bold", 8)
    pdf.drawCentredString(qr_x + qr_size / 2, qr_y - 12, "SCAN TO VERIFY")
    pdf.setFillColor(muted)
    pdf.setFont("Helvetica", 7)
    pdf.drawCentredString(qr_x + qr_size / 2, qr_y - 23, "Live certificate verification")

    pdf.setFillColor(muted)
    pdf.setFont("Helvetica-Bold", 9)
    pdf.drawCentredString(page_width / 2, 43, CERTIFICATE_ISSUER)
    pdf.showPage()
    pdf.save()

    response = HttpResponse(pdf_buffer.getvalue(), content_type="application/pdf")
    safe_registration = "".join(character for character in restaurant.registration_number if character.isalnum() or character in "-_")
    response["Content-Disposition"] = f'attachment; filename="ramjicart-certificate-{safe_registration}.pdf"'
    response["X-Content-Type-Options"] = "nosniff"
    return response


@require_GET
def verify_certificate(request, registration_number):
    restaurant = get_object_or_404(
        Restaurant, registration_number=registration_number
    )
    profile = None
    if restaurant.owner_id:
        profile = AccountProfile.objects.filter(
            user_id=restaurant.owner_id,
            role=AccountProfile.Role.RESTAURANT,
        ).first()
    verified = bool(
        restaurant.approved
        and restaurant.certificate_issued_at
        and profile
        and profile.approved
    )
    return JsonResponse(
        {
            "verified": verified,
            "issuerDetails": CERTIFICATE_ISSUER if verified else "",
            "registrationNumber": restaurant.registration_number,
            "restaurantName": restaurant.name,
            "issuedOn": (
                timezone.localtime(restaurant.certificate_issued_at).date().isoformat()
                if restaurant.certificate_issued_at
                else None
            ),
        }
    )


@csrf_protect
@require_POST
def auth_login(request):
    try:
        data = _json_body(request)
    except ValueError as error:
        return _error(str(error))
    from . import whatsapp
    if "otp" in data:
        return whatsapp.verify(request, data)
    if settings.FIREBASE_AUTH_ENABLED and data.get("firebaseIdToken"):
        identity, error = _firebase_identity(data, require_verified=True)
        if error:
            return error
        return _login_firebase_user(
            request,
            identity,
            expected_role=str(data.get("expectedRole", "")).strip(),
        )
    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))
    user = authenticate(request, username=email, password=password)
    if user is None:
        return _error("Email or password is incorrect.", 401)
    profile = _account_profile_for_user(user)
    if profile is None:
        return _error("This account is not configured. Contact support.", 403)
    if settings.FIREBASE_AUTH_ENABLED and profile.firebase_uid:
        return _error(
            "This account uses Firebase sign-in. Use its Firebase password or Google sign-in.",
            401,
        )
    if profile.role != AccountProfile.Role.CUSTOMER and not _profile_is_approved(profile):
        return _error(
            "Your account is waiting for administrator approval before login.",
            403,
        )
    return _token_response(request, user, profile, message="Login successful.")


def _account_profile_for_user(user):
    try:
        return user.account_profile
    except AccountProfile.DoesNotExist:
        return None


@csrf_protect
@require_POST
def auth_logout(request):
    if not request.user.is_authenticated:
        return _error("Please log in first.", 401)
    try:
        payload = _json_body(request)
        token = (request.COOKIES.get(REFRESH, "") if getattr(request, "browser_session", False)
                 else str(payload.get("refreshToken", "")).strip())
        if not token:
            return _error("A refresh token is required.")
        refresh = RefreshToken(token)
        if str(refresh["user_id"]) != str(request.user.pk):
            return _error("Session does not match the signed-in account.", 403)
        refresh.blacklist()
        from notifications.devices import detach
        detach(request.user, payload.get("pushToken"))
    except TokenError:
        return _error("Refresh token is invalid or has already been revoked.", 401)
    except ValueError as error:
        return _error(str(error))
    return JsonResponse({"message": "Logged out."})


@require_GET
def auth_me(request):
    if not request.user.is_authenticated:
        return _error("Please log in first.", 401)
    profile = _account_profile(request)
    if profile is None:
        return _error("Account profile is not configured.", 403)
    return JsonResponse(
        {
            "name": request.user.first_name or request.user.email,
            "email": request.user.email,
            "phone": profile.phone,
            "role": profile.role,
            "approved": profile.approved,
        }
    )


@require_GET
def categories(_request):
    cached = catalog_cache("get")
    if cached is not None:
        return JsonResponse(cached, safe=False)
    categories = Category.objects.filter(is_active=True).order_by("sort_order", "name").values("id", "name", "slug", "icon", "color", "is_active", "sort_order")
    data = [
        category
        for category in categories
        if not _is_non_veg_category(category["name"])
    ]
    catalog_cache("set", data, 60)
    return JsonResponse(data, safe=False)


@require_GET
def category_detail(request, slug):
    category = get_object_or_404(Category, slug=slug, is_active=True)
    foods = Food.objects.filter(
        category=category, available=True, restaurant__approved=True,
    ).select_related("restaurant", "category").prefetch_related("images").order_by("restaurant__name", "name")
    meta = {}
    if _location_contract_requested(request):
        try:
            area = _discovery_context(request)
        except ValueError as error:
            return _error(str(error))
        nearby = _nearby_restaurants(request, area, for_menu=True)[0] if area else []
        foods = foods.filter(restaurant_id__in=[shop.pk for shop in nearby])
        if not area:
            return JsonResponse({"location_required": True, "shops": [], "nextPage": None})
    if "page" in request.GET:
        query = request.GET.get("search", "").strip()
        if query:
            foods = foods.filter(Q(name__icontains=query) | Q(description__icontains=query) | Q(restaurant__name__icontains=query))
        if request.GET.get("veg") == "veg" and _is_non_veg_category(category.name):
            foods = foods.none()
        if request.GET.get("open") == "open":
            foods = foods.filter(restaurant_id__in=_accepting_restaurant_ids())
        rating = request.GET.get("rating")
        if rating and rating != "all":
            try:
                score = Decimal(rating)
                if not score.is_finite() or not 0 <= score <= 5:
                    return _error("Invalid rating.")
                foods = foods.filter(restaurant__rating__gte=score)
            except ArithmeticError:
                return _error("Invalid rating.")
        ordering = ["restaurant__name", "restaurant_id", "name", "pk"]
        if request.GET.get("sort") == "rating":
            ordering.insert(0, F("restaurant__rating").desc(nulls_last=True))
        elif request.GET.get("sort") == "price":
            ordering.insert(2, "price")
        foods, meta = _page(request, foods.order_by(*ordering), 20)
    restaurants = {}
    for food in foods:
        restaurant = food.restaurant
        entry = restaurants.setdefault(restaurant.id, {
            "id": restaurant.id, "name": restaurant.name,
            "photo": _restaurant_logo_url(restaurant),
            "open": restaurant.accepts_orders_now(),
            "deliveryTime": restaurant.delivery_time,
            "rating": float(restaurant.rating) if restaurant.rating is not None else None,
            "items": [],
        })
        entry["items"].append({
            "id": food.id, "name": food.name, "description": food.description,
            "photo": _food_image_url(food, request),
            "image": _food_image_url(food, request),
            "images": _food_images_payload(food, request),
            "price": float(food.price),
            "variants": _grocery_options(food),
            "addons": food.addons or [],
            "quantityUnit": food.quantity_unit,
            "veg": not _is_non_veg_category(category.name),
            "category": category.name,
            "available": food.available,
            "restaurantOpen": restaurant.accepts_orders_now(),
        })
    return JsonResponse({
        "category": {"id": category.id, "name": category.name, "slug": category.slug,
                      "icon": category.icon, "color": category.color,
                      "isActive": category.is_active, "sortOrder": category.sort_order},
        **meta,
        "shops": list(restaurants.values()),
    })


def _non_veg_category_ids():
    return [
        category_id
        for category_id, name in Category.objects.values_list("id", "name")
        if _is_non_veg_category(name)
    ]


def _is_non_veg_category(name):
    normalized = "".join(character for character in str(name).lower() if character.isalpha())
    return normalized.startswith("nonveg") or normalized.startswith("nonvegetarian")


def _order_public_number(order):
    return str(order.id).split("-")[0].upper()


def _page(request, rows, size):
    """Older clients expect the full collection. New clients opt into bounded pages."""
    if "page" not in request.GET:
        return rows, {}
    raw = request.GET.get("page", "")
    page = max(1, int(raw)) if raw.isdecimal() and len(raw) <= 7 else 1
    start = (page - 1) * size
    batch = list(rows[start:start + size + 1])
    return batch[:size], {"nextPage": page + 1 if len(batch) > size else None}


def _rank_shops(shops, distances, location_key):
    # Use a common cache across locations, without customer identifiers.
    stats = cache.get("shop-performance-v1")
    if stats is None:
        stats = {}
        recent = Order.objects.filter(
            created_at__gte=timezone.now() - timedelta(days=30),
            status__in=[Order.Status.COMPLETED, Order.Status.CANCELLED],
        ).order_by().values("restaurant_id").annotate(
            done=Count("pk", filter=Q(status=Order.Status.COMPLETED)),
            total=Count("pk"),
            minutes=Avg("preparing_minutes", filter=Q(status=Order.Status.COMPLETED)),
        )
        for row in recent:
            done = row["done"]
            # Preparation minutes are estimates, not measured delivery times.
            stats[row["restaurant_id"]] = (
                15 * min(done / 100, 1)
                + 15 * max(0, 1 - (row["minutes"] or 30) / 60)
                + 10 * (done + 5) / (row["total"] + 6)
            )
        cache.set("shop-performance-v1", stats, 120)
    cutoff = timezone.now() - timedelta(days=14)
    def key(shop):
        distance = distances.get(shop.pk)
        if distance is None:
            matches = location_key(shop)[1:-1]
            proximity = -sum(m * 2 ** i for i, m in enumerate(reversed(matches))) / max(1, 2 ** len(matches) - 1)
        else:
            proximity = max(0, 1 - distance / max(0.01, float(settings.CUSTOMER_DISCOVERY_RADIUS_KM)))
        rating = float(shop.rating) if shop.rating is not None else 3.5
        score = 35 * proximity + 4 * min(rating, 5) + stats.get(shop.pk, 15)
        if shop.created_at >= cutoff:
            score += 10
        return (distance if distance is not None else 0, -score, location_key(shop), shop.pk)
    shops.sort(key=key)


def _accepting_restaurant_ids():
    # Keep this subquery in sync with Restaurant.accepts_orders_now(), including overnight hours.
    now = timezone.localtime().time()
    normal = Q(opens_at__lte=now, closes_at__gt=now)
    overnight = Q(opens_at__gt=F("closes_at")) & (Q(opens_at__lte=now) | Q(closes_at__gt=now))
    return Restaurant.objects.filter(approved=True, accepting_orders=True).filter(
        Q(opening_hours_enabled=False) | Q(opens_at__isnull=True) | Q(closes_at__isnull=True)
        | Q(opens_at=F("closes_at")) | normal | overnight
    ).values_list("pk", flat=True)


def _menu_query(request, location):
    """Share the discovery filters and load just the related fields used by cards."""
    if location is None:
        distances = {}
        restaurant_ids = _accepting_restaurant_ids()
    else:
        restaurants, distances = _nearby_restaurants(request, location, for_menu=True)
        restaurant_ids = [restaurant.id for restaurant in restaurants]
    menu = Food.objects.filter(
        available=True,
        restaurant__approved=True,
        restaurant_id__in=restaurant_ids,
    ).filter(Q(stock_quantity__isnull=True) | Q(stock_quantity__gt=0)).exclude(category_id__in=_non_veg_category_ids()).select_related(
        "restaurant", "category"
    ).only(
        "id", "name", "description", "image", "image_file", "price",
        "available", "quantity_unit", "variants", "addons",
        "category__name", "restaurant__name", "restaurant__latitude",
        "restaurant__longitude", "restaurant__accepting_orders",
        "restaurant__opening_hours_enabled", "restaurant__opens_at", "restaurant__closes_at",
    ).prefetch_related("images")
    return menu, distances


@require_GET
def popular_foods(request):
    try:
        location = _discovery_context(request)
    except ValueError as error:
        return _error(str(error))
    if location is None and _location_contract_requested(request):
        return JsonResponse({"foods": [], "location_required": True})

    base_query, distances = _menu_query(request, location)
    confirmed_statuses = [
        Order.Status.PLACED,
        Order.Status.PAID,
        Order.Status.ACCEPTED,
        Order.Status.PREPARING,
        Order.Status.READY_FOR_PICKUP,
        Order.Status.ASSIGNED,
        Order.Status.PICKED_UP,
        Order.Status.OUT_FOR_DELIVERY,
        Order.Status.COMPLETED,
    ]
    # Zero-order items fill any remaining slots in the same query.
    # Cache only IDs, never prices, stock, opening hours or customer data.
    key = None
    if request.GET.get("ranked") == "1":
        from django.core.exceptions import EmptyResultSet
        try:
            sql, params = base_query.query.sql_with_params()
        except EmptyResultSet:
            return JsonResponse([], safe=False)
        key = "popular-v1:" + hashlib.sha256(repr((sql, params)).encode()).hexdigest()
    counts = cache.get(key) if key else None
    ids = list(counts) if counts is not None else None
    food_list = list(base_query.filter(pk__in=ids)) if ids else []
    if ids is None or len(food_list) != len(ids):
        food_list = list(
            base_query.annotate(
                order_count=Sum(
                    "orderitem__quantity",
                    filter=Q(orderitem__order__status__in=confirmed_statuses),
                    default=0,
                )
            )
            .order_by("-order_count", "name", "pk")[:4]
        )
        if key:
            cache.set(key, {food.pk: food.order_count for food in food_list}, 60)
    else:
        for food in food_list:
            food.order_count = counts[food.pk]
        food_list.sort(key=lambda food: ids.index(food.pk))
    food_list.sort(
        key=lambda food: (distances.get(food.restaurant_id, float("inf")), food.name.casefold())
    )

    return JsonResponse(
        [
            {
                "id": food.id,
                "name": food.name,
                "description": food.description,
                "image": _food_image_url(food, request),
                "images": _food_images_payload(food, request),
                "price": float(food.price),
                "restaurantId": food.restaurant_id,
                "restaurantName": food.restaurant.name,
                "categoryId": food.category_id,
                "category": food.category.name if food.category else "",
                "orderCount": int(getattr(food, "order_count", 0) or 0),
                "distance_km": (
                    round(distances[food.restaurant_id], 1)
                    if food.restaurant_id in distances
                    else None
                ),
                "variants": _grocery_options(food),
                "addons": food.addons or [],
                "available": food.available,
                "restaurantOpen": food.restaurant.accepts_orders_now(),
                "quantityUnit": food.quantity_unit,
            }
            for food in food_list
        ],
        safe=False,
    )


@require_GET
def customer_restaurants(request):
    try:
        location = _discovery_context(request)
    except ValueError as error:
        return _error(str(error))
    if location is None:
        return JsonResponse({"restaurants": [], "location_required": True})
    nearby_landmark = request.GET.get("nearbyLandmark", "").strip()
    market = request.GET.get("market", "").strip()
    if len(nearby_landmark) > 160 or len(market) > 160:
        return _error("Location details are too long.")

    restaurant_list, distances = _nearby_restaurants(request, location)
    has_coordinates = location["latitude"] is not None
    city = location["city"]
    pincode = location["pincode"]

    def location_match(restaurant):
        landmark_match = bool(
            nearby_landmark
            and restaurant.nearby_landmark.casefold()
            == nearby_landmark.casefold()
        )
        market_match = bool(
            market and restaurant.market.casefold() == market.casefold()
        )
        pincode_match = bool(pincode and restaurant.pincode == pincode)
        city_match = bool(city and restaurant.city.casefold() == city.casefold())
        return landmark_match, market_match, pincode_match, city_match

    def location_sort_key(restaurant):
        if has_coordinates:
            return 0, distances[restaurant.id], restaurant.name.casefold()
        matches = location_match(restaurant)
        supplied = (nearby_landmark, market, pincode, city)
        priority = tuple(
            -int(match)
            for match, value in zip(matches, supplied)
            if value
        )
        return (1, *priority, restaurant.name.casefold())

    if not has_coordinates:
        restaurant_list.sort(key=location_sort_key)

    # Fetch only unique category labels after the distance filter.
    categories = {}
    labels = Food.objects.filter(
        restaurant_id__in=[shop.pk for shop in restaurant_list],
        available=True, category__isnull=False,
    ).order_by().values_list("restaurant_id", "category__name").distinct()
    for shop_id, name in labels:
        if not _is_non_veg_category(name):
            categories.setdefault(shop_id, []).append(name)

    meta = {}
    if "page" in request.GET:
        all_categories = sorted({label for values in categories.values() for label in values})
        selected = {x.strip().casefold() for x in request.GET.get("shopCategory", "").split("|") if x.strip()}
        if selected:
            restaurant_list = [shop for shop in restaurant_list if any(
                label.casefold() in selected for label in categories.get(shop.pk, [])
            )]
        text = request.GET.get("shopSearch", "").strip().casefold()
        if text:
            restaurant_list = [shop for shop in restaurant_list if text in " ".join([
                shop.name, shop.address, shop.nearby_landmark, shop.market, shop.city,
                *categories.get(shop.pk, [])
            ]).casefold()]
        _rank_shops(restaurant_list, distances, location_sort_key)
        restaurant_list, meta = _page(request, restaurant_list, 12)
        meta["categories"] = all_categories
        # Only hydrate full profiles for the shops in this response.
        profiles = Restaurant.objects.filter(approved=True, accepting_orders=True).in_bulk(
            [shop.pk for shop in restaurant_list]
        )
        restaurant_list = [profiles[r.pk] for r in restaurant_list if r.pk in profiles]
    return JsonResponse(
        {
            **meta,
            "restaurants": [
                {
                    "proximityMatch": (
                        f"{distances[restaurant.id]:.1f} km away"
                        if restaurant.id in distances
                        else "Nearby landmark"
                        if location_match(restaurant)[0]
                        else "Same market"
                        if location_match(restaurant)[1]
                        else "Same PIN code"
                        if location_match(restaurant)[2]
                        else "Same city"
                        if location_match(restaurant)[3]
                        else "Location not set"
                    ),
                    "id": restaurant.id,
                    "name": restaurant.name,
                    "address": restaurant.address,
                    "city": restaurant.city,
                    "pincode": restaurant.pincode,
                    "nearbyLandmark": restaurant.nearby_landmark,
                    "market": restaurant.market,
                    "latitude": (
                        float(restaurant.latitude)
                        if restaurant.latitude is not None
                        else None
                    ),
                    "longitude": (
                        float(restaurant.longitude)
                        if restaurant.longitude is not None
                        else None
                    ),
                    "distanceKm": (
                        round(distances[restaurant.id], 2)
                        if restaurant.id in distances
                        else None
                    ),
                    "distance_km": (
                        round(distances[restaurant.id], 1)
                        if restaurant.id in distances
                        else None
                    ),
                    "logo": _restaurant_logo_url(restaurant),
                    "categories": sorted(categories.get(restaurant.id, [])),
                }
                for restaurant in restaurant_list
            ]
        }
    )


@require_GET
def foods(request):
    restaurant_id = request.GET.get("restaurantId")
    if restaurant_id:
        try:
            restaurant_id = int(restaurant_id)
        except ValueError:
            return _error("restaurantId must be a number.")
    try:
        location = _discovery_context(request)
    except ValueError as error:
        return _error(str(error))
    if (
        location is None
        and not restaurant_id
        and _location_contract_requested(request)
    ):
        return JsonResponse({"foods": [], "location_required": True})

    queryset, distances = _menu_query(request, None if restaurant_id else location)
    has_coordinates = bool(location and location["latitude"] is not None and not restaurant_id)
    category_id = request.GET.get("categoryId")
    if category_id:
        try:
            category_id = int(category_id)
        except ValueError:
            return _error("categoryId must be a number.")
        queryset = queryset.filter(category_id=category_id)
    if restaurant_id:
        queryset = queryset.filter(restaurant_id=restaurant_id)
    meta = {}
    if "page" in request.GET and restaurant_id:
        meta["menuCategories"] = list(queryset.order_by().values("category__name").annotate(count=Count("pk")))
        category = request.GET.get("menuCategory", "")
        if category:
            queryset = queryset.filter(category__name=category)
    search = request.GET.get("search", "").strip()
    if search:
        queryset = queryset.filter(
            Q(name__icontains=search)
            | Q(description__icontains=search)
            | (Q(category__name__icontains=search) if restaurant_id else Q(restaurant__name__icontains=search))
        )
    if has_coordinates and distances:
        # Same shop ranking for every item, without hydrating all menu rows.
        rank = Case(*(When(restaurant_id=pk, then=Value(i))
                      for i, pk in enumerate(sorted(distances, key=distances.get))),
                    default=Value(len(distances)))
    else:
        rank = Lower("restaurant__name")
    queryset = queryset.order_by(rank, Lower("name"), "pk")
    batch, page_info = _page(request, queryset, 15 if search else 20)
    food_list = list(batch)
    # Evaluate opening hours once per shop, within this request only.
    open_by_shop = {}
    for food in food_list:
        if food.restaurant_id not in open_by_shop:
            open_by_shop[food.restaurant_id] = food.restaurant.accepts_orders_now()
    data = [
        {
            "id": food.id,
            "name": food.name,
            "description": food.description,
            "image": _food_image_url(food, request),
            "images": _food_images_payload(food, request),
            "price": float(food.price),
            "variants": _grocery_options(food),
            "addons": food.addons or [],
            "quantityUnit": food.quantity_unit,
            "restaurantId": food.restaurant_id,
            "restaurantName": food.restaurant.name,
            "categoryId": food.category_id,
            "category": food.category.name if food.category else "",
            "available": food.available,
            "restaurantOpen": open_by_shop[food.restaurant_id],
            "restaurantAcceptingOrders": open_by_shop[food.restaurant_id],
            "restaurantLatitude": (
                float(food.restaurant.latitude)
                if food.restaurant.latitude is not None
                else None
            ),
            "restaurantLongitude": (
                float(food.restaurant.longitude)
                if food.restaurant.longitude is not None
                else None
            ),
            "restaurantDistanceKm": (
                round(distances[food.restaurant_id], 2)
                if food.restaurant_id in distances else None
            ),
            "distance_km": (
                round(distances[food.restaurant_id], 1)
                if food.restaurant_id in distances
                else None
            ),
        }
        for food in food_list
    ]
    if page_info:
        return JsonResponse({"foods": data, **page_info, **meta})
    return JsonResponse(data, safe=False)


@require_GET
def customer_food_detail(request, food_id):
    food = get_object_or_404(
        Food.objects.select_related("restaurant", "category").prefetch_related("images"),
        id=food_id,
    )
    return JsonResponse({
        "id": food.id,
        "name": food.name,
        "description": food.description,
        "image": _food_image_url(food, request),
        "images": _food_images_payload(food, request),
        "price": float(food.price),
        "variants": food.variants or [],
        "addons": food.addons or [],
        "quantityUnit": food.quantity_unit,
        "category": food.category.name if food.category else "",
        "categoryId": food.category_id,
        "available": food.available,
        "restaurantId": food.restaurant_id,
        "restaurantName": food.restaurant.name,
        "restaurantOpen": food.restaurant.accepts_orders_now(),
    })


def _order_items(data):
    submitted_items = data.get("items")
    if not isinstance(submitted_items, list) or not 1 <= len(submitted_items) <= 50:
        raise ValueError("Provide between 1 and 50 order items.")

    items = []
    restaurant_id = None
    requested_quantities = {}
    parsed = []
    for submitted in submitted_items:
        if not isinstance(submitted, dict):
            raise ValueError("Each item must be an object.")
        try:
            food_id = int(submitted.get("foodId", submitted.get("itemId", submitted.get("id"))))
            quantity = Decimal(str(submitted.get("quantity")))
        except (TypeError, ValueError, InvalidOperation):
            raise ValueError("Each item needs a valid foodId and quantity.")
        if (
            food_id <= 0
            or not quantity.is_finite()
            or quantity != quantity.quantize(Decimal("0.01"))
            or not Decimal("0.05") <= quantity <= MAX_ORDER_ITEM_QUANTITY
        ):
            raise ValueError("Item quantities must be between 0.05 and 99.")

        parsed.append((food_id, quantity, submitted))

    foods_by_id = (
        Food.objects.filter(available=True, restaurant_id__in=_accepting_restaurant_ids())
        .filter(Q(stock_quantity__isnull=True) | Q(stock_quantity__gt=0))
        .exclude(category_id__in=_non_veg_category_ids())
        .select_related("restaurant", "category")
        .in_bulk({food_id for food_id, _, _ in parsed})
    )
    for food_id, quantity, submitted in parsed:
        food = foods_by_id.get(food_id)
        if food is None:
            raise ValidationError("An item is unavailable.")
        if restaurant_id is not None and restaurant_id != food.restaurant_id:
            raise ValidationError("An order can contain items from only one restaurant.")
        restaurant_id = food.restaurant_id
        if food.stock_quantity is not None and quantity > food.stock_quantity:
            raise ValidationError(f"Only {food.stock_quantity} item(s) are currently in stock.")
        if food.quantity_unit == "piece" and quantity != quantity.to_integral_value():
            raise ValidationError("Piece quantities must be whole numbers.")

        variant_id = str(submitted.get("variantId", "")).strip()
        variants = food.variants or []
        variant = next(
            (option for option in variants if str(option.get("id", "")) == variant_id),
            None,
        ) if variant_id else None
        if variant_id and variant is None:
            raise ValidationError("Choose a valid item variant.")
        if variants and not variant_id:
            raise ValidationError("Choose an item variant.")
        variant_name = str(variant.get("name", "")) if variant else ""
        unit_price = Decimal(str(variant["price"])) if variant else food.price

        addon_ids = submitted.get("addonIds", [])
        if not isinstance(addon_ids, list) or len(addon_ids) > 20:
            raise ValueError("addonIds must be a list of at most 20 ids.")
        addon_ids = [str(addon_id).strip() for addon_id in addon_ids]
        if len(set(addon_ids)) != len(addon_ids):
            raise ValueError("An add-on may only be selected once.")
        available_addons = {
            str(option.get("id", "")): option for option in (food.addons or [])
        }
        if any(addon_id not in available_addons for addon_id in addon_ids):
            raise ValidationError("An add-on is unavailable.")
        selected_addons = [
            {
                "id": addon_id,
                "name": available_addons[addon_id]["name"],
                "price": str(money(available_addons[addon_id]["price"])),
            }
            for addon_id in addon_ids
        ]
        unit_price = money(
            unit_price
            + sum((Decimal(addon["price"]) for addon in selected_addons), Decimal("0"))
        )
        items.append(
            (food, quantity, variant_name, variant_id, selected_addons, unit_price)
        )
        requested_quantities[food.pk] = requested_quantities.get(
            food.pk, Decimal("0")
        ) + quantity

    for food_id, quantity in requested_quantities.items():
        food = foods_by_id[food_id]
        if food.stock_quantity is not None and quantity > food.stock_quantity:
            raise ValidationError(f"Only {food.stock_quantity} item(s) are currently in stock.")

    return items


def _quote_for_items(data, order_type, *, preview=False):
    items = _order_items(data)
    if not items:
        raise ValidationError("Your order is empty or contains unavailable food.")
    item_total, restaurant = _order_summary(items)
    if restaurant is None:
        raise ValidationError("An order can contain food from only one restaurant.")
    return items, restaurant, quote_order(
        restaurant,
        item_total,
        order_type,
        data.get("deliveryOption", ""),
        preview=preview,
    )


def _quote_json_data(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {key: _quote_json_data(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_quote_json_data(item) for item in value]
    return value


def _delivery_option_snapshot_data(order):
    option_names = dict(DeliverySpeedOption.Code.choices)
    return {
        "deliveryOption": order.delivery_option,
        "deliveryOptionName": "Scheduled" if order.delivery_option == "free_slot" and order.delivery_fee else option_names.get(order.delivery_option, ""),
        "scheduledDate": order.scheduled_date.isoformat() if order.scheduled_date else "",
        "deliveryTimeText": (f"{order.scheduled_date:%d %b %Y} - " if order.scheduled_date else "") + order.delivery_time_text,
    }


@csrf_protect
@require_POST
def checkout_quote(request):
    role_error = _require_role(request, AccountProfile.Role.CUSTOMER)
    if role_error:
        return role_error
    try:
        data = _json_body(request)
        order_type = data.get("orderType", "")
        _, _, quote = _quote_for_items(data, order_type, preview=data.get("autoSelectMode") is True)
        from .rewards import discount
        if (data.get("coinBlocks") or data.get("coupon")) and "rewards" in website_state(request)["pausedFeatures"]:
            return _error("Rewards are paused. Refresh checkout without a discount.", 409)
        discount(request.user, data, quote)
    except ValueError as error:
        return _error(str(error))
    except ValidationError as error:
        return _error("; ".join(error.messages))
    except PricingSettings.DoesNotExist:
        return _error("Marketplace pricing is not configured.", 503)
    return JsonResponse(_quote_json_data(quote))


def _matching_checkout(customer, key, fingerprint):
    orders = Order.objects.filter(customer=customer)
    previous = orders.filter(checkout_key=key).first()
    if previous:
        return previous
    # Independent tabs generate different keys for the same checkout.
    return orders.filter(
        checkout_hash=fingerprint, created_at__gte=timezone.now() - timedelta(seconds=30),
    ).exclude(status__in=[Order.Status.CANCELLED, Order.Status.PAYMENT_FAILED]).order_by("-created_at").first()


def _checkout_retry(order, fingerprint, legacy_hash):
    if order.checkout_hash not in (fingerprint, legacy_hash):
        return _error("Checkout details changed. Review the order.", 409)
    if order.status in (Order.Status.CANCELLED, Order.Status.PAYMENT_FAILED):
        return JsonResponse({"detail": "This checkout closed. Please place a new order.", "closed": True}, status=409)
    pending = order.status == Order.Status.PAYMENT_PENDING
    if pending and not order.cashfree_payment_session_id:
        return _error("Payment is being initialized. Please retry shortly.", 409)
    return JsonResponse({
        "orderId": str(order.pk), "orderNumber": _order_public_number(order),
        "dailyOrderNumber": order.daily_order_number, "status": order.status,
        "confirmationCode": "" if pending else order.confirmation_code,
        "paymentRequired": pending, "cashfreeMode": settings.CASHFREE_ENVIRONMENT,
        "paymentSessionId": order.cashfree_payment_session_id if pending else "",
    })


@csrf_protect
@require_POST
def create_order(request):
    role_error = _require_role(request, AccountProfile.Role.CUSTOMER)
    if role_error:
        return role_error
    try:
        data = _json_body(request)
        key = uuid.UUID(str(data["checkoutKey"])) if "checkoutKey" in data else None
        expected_online = data.pop("expectOnline", None)
        fingerprint = ""
        if key:
            # Keep retries of checkouts created before this change working.
            legacy_hash = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
            data.pop("checkoutKey")
            fingerprint = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
            previous = _matching_checkout(request.user, key, fingerprint)
            if previous:
                return _checkout_retry(previous, fingerprint, legacy_hash)
        disabled = website_state(request)["pausedFeatures"]
        online = settings.CASHFREE_ENABLED and "payment" not in disabled
        if ((expected_online is not None and expected_online is not online) or
                ("payment" in disabled and expected_online is not False)):
            return _error("Payment mode changed. Reload checkout and confirm the new amounts.", 409)
        order_type = data.get("orderType", "")
        items, restaurant, quote = _quote_for_items(data, order_type)
        from .rewards import discount
        if "rewards" in disabled and (data.get("coinBlocks") or data.get("coupon")):
            return _error("Rewards are paused. Refresh checkout without a discount.", 409)
        original_quote = quote.copy()
        discount(request.user, data, quote)
    except ValueError as error:
        return _error(str(error))
    except ValidationError as error:
        return _error("; ".join(error.messages))
    except PricingSettings.DoesNotExist:
        return _error("Pricing could not be loaded. Please try again.", 503)

    if any(k in data and data[k] != _quote_json_data(quote[k]) for k in
           ("scheduledDate", "customerTotal", "gatewayAmount")):
        return _error("Price or slot changed. Refresh checkout and review the total.", 409)
    # A fully waived fee has no online portion to collect.
    online = online and quote["gatewayAmount"] > 0
    is_delivery = order_type == Order.OrderType.DELIVERY
    delivery_address = str(data.get("deliveryAddress") or "").strip() if is_delivery else ""
    try:
        delivery_latitude, delivery_longitude = _coordinates_from_data(data) if is_delivery else (None, None)
    except ValueError as error:
        return _error(str(error))
    profile = _account_profile(request)
    customer_name = request.user.get_full_name().strip() or request.user.email
    customer_phone = profile.phone
    customer_email = request.user.email
    if not customer_phone:
        return _error("Add a phone number to your account before ordering.")
    if order_type == Order.OrderType.DELIVERY and not delivery_address:
        return _error("A delivery address is required for delivery orders.")
    if is_delivery:
        if delivery_latitude is None:
            return _error("Confirm the delivery pin on the map before ordering.")
        if restaurant.latitude is None or restaurant.longitude is None:
            return _error("This restaurant has no delivery pin. Choose another restaurant.", 409)
        radius = settings.CUSTOMER_DISCOVERY_RADIUS_KM
        if _distance_km(delivery_latitude, delivery_longitude, restaurant.latitude, restaurant.longitude) > radius:
            return _error(f"Delivery is limited to {radius:g} km. Change the pin or choose a nearer restaurant.", 409)
    if len(delivery_address) > 2000:
        return _error("Delivery address is too long.")
    confirmation_code = f"{secrets.randbelow(10000):04d}"

    try:
        with transaction.atomic():
            if key:
                # Serialize this customer's check and insert, even when no order exists yet.
                AccountProfile.objects.select_for_update().only("pk").get(pk=profile.pk)
                previous = _matching_checkout(request.user, key, fingerprint)
                if previous:
                    return _checkout_retry(previous, fingerprint, legacy_hash)
            quantity_by_food = {}
            for food, quantity, *_options in items:
                quantity_by_food[food.pk] = quantity_by_food.get(
                    food.pk, Decimal("0")
                ) + quantity
            # Acquire overlapping carts' locks in the same order.
            locked_foods = {
                row.pk: row for row in Food.objects.select_for_update()
                .filter(pk__in=quantity_by_food, restaurant_id=restaurant.pk).order_by("pk")
            }
            if len(locked_foods) != len(quantity_by_food):
                raise ValidationError("An item is no longer available.")
            for food_id, requested_quantity in quantity_by_food.items():
                locked_food = locked_foods[food_id]
                if not locked_food.available or locked_food.stock_quantity == 0 or (
                    locked_food.stock_quantity is not None
                    and locked_food.stock_quantity < requested_quantity
                ):
                    raise ValidationError(f"{locked_food.name} no longer has enough stock.")
            for original, *_ in items:
                current = locked_foods[original.pk]
                if any(getattr(current, field) != getattr(original, field)
                       for field in ("price", "addons", "variants", "quantity_unit", "category_id")):
                    raise ValidationError("Product changed. Refresh checkout before placing your order.")
            locked_items = [
                (locked_foods[food.pk], quantity, variant_name, variant_id, addons, unit_price)
                for food, quantity, variant_name, variant_id, addons, unit_price in items
            ]
            order_day = timezone.localdate()
            try:
                sequence = DailyOrderSequence.objects.select_for_update().get(day=order_day)
            except DailyOrderSequence.DoesNotExist:
                try:
                    with transaction.atomic():
                        sequence = DailyOrderSequence.objects.create(day=order_day, last_number=0)
                except IntegrityError:
                    sequence = DailyOrderSequence.objects.select_for_update().get(day=order_day)
            sequence.last_number += 1
            sequence.save(update_fields=["last_number"])
            order = Order.objects.create(
                checkout_key=key, checkout_hash=fingerprint,
                scheduled_date=date.fromisoformat(quote["scheduledDate"]) if quote["scheduledDate"] else None,
                order_day=order_day,
                daily_order_number=sequence.last_number,
                customer=request.user,
                customer_name=customer_name,
                customer_email=customer_email,
                customer_phone=customer_phone,
                delivery_address=delivery_address,
                delivery_latitude=(
                    delivery_latitude
                    if order_type == Order.OrderType.DELIVERY
                    else None
                ),
                delivery_longitude=(
                    delivery_longitude
                    if order_type == Order.OrderType.DELIVERY
                    else None
                ),
                restaurant=restaurant,
                order_type=order_type,
                item_total=quote["itemTotal"],
                commission_percentage=quote["commissionPercentage"],
                commission_amount=quote["commissionAmount"],
                delivery_fee=quote["deliveryFee"],
                delivery_option=quote["deliveryOption"],
                delivery_time_text=quote["deliveryTimeText"],
                platform_fee=quote["platformFee"],
                customer_total=quote["customerTotal"],
                restaurant_payout=quote["restaurantPayout"],
                gateway_amount=quote["gatewayAmount"],
                confirmation_code=confirmation_code,
                status=(
                    Order.Status.PAYMENT_PENDING
                    if online
                    else Order.Status.PLACED
                ),
                gateway_payment_status=(
                    "pending" if online else "not_required"
                ),
            )
            OrderItem.objects.bulk_create(
                [
                    OrderItem(
                        order=order,
                        food=food,
                        sale_category=food.category.name if food.category else "Uncategorised",
                        food_name=(f"{food.name} ({variant_name})" if variant_name else food.name)[:160],
                        variant_name=variant_name,
                        variant_id=variant_id,
                        addons=addons,
                        unit_price=unit_price,
                        quantity=quantity,
                        line_total=money(unit_price * quantity),
                    )
                    for food, quantity, variant_name, variant_id, addons, unit_price in locked_items
                ]
            )
            discount(request.user, data, original_quote, order)
            deduct_locked_stock(order, locked_foods, quantity_by_food)
    except IntegrityError:
        previous = Order.objects.filter(customer=request.user, checkout_key=key).first() if key else None
        if previous:
            return _checkout_retry(previous, fingerprint, legacy_hash)
        raise
    except ValidationError as error:
        return _error(" ".join(error.messages), 409)

    payment_session_id = ""
    if online:
        # Use the local UUID as Cashfree's order ID so webhook/return lookups
        # are unambiguous and retries never create a second local order.
        order.cashfree_order_id = str(order.id)
        order.save(update_fields=["cashfree_order_id"])
        return_url = settings.CASHFREE_RETURN_URL or (
            request.build_absolute_uri("/orderpage.html")
            + "?id={order_id}&payment=return"
        )
        webhook_url = settings.CASHFREE_WEBHOOK_URL or request.build_absolute_uri(
            reverse("cashfree-webhook")
        )
        try:
            cashfree_order = _cashfree_api(
                "POST",
                "/orders",
                {
                    "order_id": str(order.id),
                    "order_amount": float(order.gateway_amount),
                    "order_currency": "INR",
                    "customer_details": {
                        "customer_id": f"ramjicart_{request.user.pk}",
                        "customer_name": customer_name[:100],
                        "customer_email": customer_email,
                        "customer_phone": customer_phone,
                    },
                    "order_meta": {
                        "return_url": return_url,
                        "notify_url": webhook_url,
                    },
                    "order_note": f"Ramjicart order {str(order.id)[:8]}",
                },
            )
        except RuntimeError as error:
            _fail_pending_payment(order.pk, "error")
            return _error(str(error), 502)
        payment_session_id = str(cashfree_order.get("payment_session_id", ""))
        if not payment_session_id:
            logger.error("Cashfree create order response has no payment session ID")
            _fail_pending_payment(order.pk, "error")
            return _error("Cashfree did not return a payment session. Please try again.", 502)
        order.cashfree_payment_session_id = payment_session_id
        order.save(update_fields=["cashfree_payment_session_id"])

    return JsonResponse(
        {
            "orderId": str(order.id),
            "orderNumber": _order_public_number(order),
            "dailyOrderNumber": order.daily_order_number,
            "customerName": customer_name,
            "customerEmail": customer_email,
            "customerPhone": customer_phone,
            "confirmationCode": "" if online else confirmation_code,
            "status": order.status,
            "paymentRequired": online,
            "paymentSessionId": payment_session_id,
            "cashfreeMode": settings.CASHFREE_ENVIRONMENT,
            "quote": _quote_json_data(quote),
        },
        status=201,
    )


@require_GET
def order_detail(request, order_id):
    role_error = _require_role(request, AccountProfile.Role.CUSTOMER)
    if role_error:
        return role_error
    tracking = request.GET.get("tracking") == "1"
    query = Order.objects.select_related("restaurant", "delivery_partner")
    if not tracking:
        query = query.prefetch_related("items__food__images")
    order = get_object_or_404(query, id=order_id, customer=request.user)
    data = {
        "id": str(order.id),
        "orderNumber": _order_public_number(order),
        "dailyOrderNumber": order.daily_order_number,
        "status": order.status,
        "rejectionReason": order.rejection_reason,
        "preparingMinutes": order.preparing_minutes,
        "refundStatus": order.refund_status,
        "statusText": {
            Order.Status.PLACED: "Order sent to restaurant",
            Order.Status.PAYMENT_PENDING: "Waiting for payment",
            Order.Status.PAID: "Order confirmed",
            Order.Status.ACCEPTED: "Restaurant accepted your order",
            Order.Status.PREPARING: "Your food is being prepared",
            Order.Status.READY_FOR_PICKUP: "Ready for pickup",
            Order.Status.ASSIGNED: "Delivery partner assigned",
            Order.Status.PICKED_UP: "Picked up",
            Order.Status.OUT_FOR_DELIVERY: "Your food is on the way!",
            Order.Status.COMPLETED: "Order collected" if order.order_type == "pickup" else "Order delivered",
            Order.Status.CANCELLED: "Order cancelled",
            Order.Status.PAYMENT_FAILED: "Payment failed",
        }[order.status],
        "orderType": order.order_type,
        "deliveryAddress": order.delivery_address,
        **_delivery_option_snapshot_data(order),
        "deliveryCoordinates": (
            {
                "latitude": float(order.delivery_latitude),
                "longitude": float(order.delivery_longitude),
            }
            if order.delivery_latitude is not None
            and order.delivery_longitude is not None
            else None
        ),
        "itemTotal": float(order.item_total),
        "commission": float(order.commission_amount),
        "deliveryFee": float(order.delivery_fee),
        "platformFee": float(order.platform_fee),
        "discount": 0,
        "restaurantPayout": float(order.restaurant_payout),
        "collectAmount": float(order.customer_total - (order.gateway_amount if order.gateway_payment_status == "success" else 0)),
        "total": float(order.customer_total),
        "confirmationCode": (
            order.confirmation_code
            if order.status not in {
                Order.Status.PAYMENT_PENDING,
                Order.Status.PAYMENT_FAILED,
            }
            else ""
        ),
        "orderTypeText": "Restaurant pickup" if order.order_type == "pickup" else "Home delivery",
        "paymentMethod": "Pay at restaurant" if order.order_type == "pickup" else "Pay on delivery",
        "estimatedArrival": "Pickup" if order.order_type == "pickup" else "To be confirmed",
        "timeline": _order_timeline(order.status, order.order_type),
        "restaurant": {
            "id": order.restaurant_id,
            "name": order.restaurant.name,
            "details": order.restaurant.address,
            "image": _restaurant_logo_url(order.restaurant),
            "location": (
                {
                    "latitude": float(order.restaurant.latitude),
                    "longitude": float(order.restaurant.longitude),
                }
                if order.restaurant.latitude is not None
                and order.restaurant.longitude is not None
                else None
            ),
        },
        "deliveryLocation": (
            _latest_delivery_location(order.delivery_partner)
            if order.delivery_partner_id
            and order.status in {
                Order.Status.ASSIGNED,
                Order.Status.PICKED_UP,
                Order.Status.OUT_FOR_DELIVERY,
            }
            else None
        ),
        "items": [
            {
                "name": item.food_name,
                "price": float(item.unit_price),
                "quantity": float(item.quantity),
                "image": _food_image_url(item.food, request),
                "images": _food_images_payload(item.food, request),
                "variantId": item.variant_id,
                "addons": item.addons,
            }
            for item in (() if tracking else order.items.all())
        ],
    }
    if tracking:
        del data["items"]
    return JsonResponse(data)


@require_GET
def cashfree_payment_status(request, order_id):
    role_error = _require_role(request, AccountProfile.Role.CUSTOMER)
    if role_error:
        return role_error
    order = get_object_or_404(Order, id=order_id, customer=request.user)
    return _check_gateway_payment(order)


def _check_gateway_payment(order):
    if not settings.CASHFREE_ENABLED:
        return JsonResponse({"enabled": False, "status": order.gateway_payment_status})
    if order.gateway_payment_status == "success" and order.status not in (Order.Status.CANCELLED, Order.Status.PAYMENT_FAILED):
        return JsonResponse({"enabled": True, "status": "success", "orderStatus": order.status})
    if not order.cashfree_order_id:
        return _error("Cashfree order was not initialized.", 409)
    try:
        cashfree_order = _cashfree_api(
            "GET", f"/orders/{order.cashfree_order_id}"
        )
        if cashfree_order.get("order_status") == "PAID":
            payments = _cashfree_api(
                "GET", f"/orders/{order.cashfree_order_id}/payments"
            )
            for payment in payments if isinstance(payments, list) else []:
                if payment.get("payment_status") != "SUCCESS":
                    continue
                payment_result = _mark_cashfree_order_paid(
                    order.cashfree_order_id,
                    payment.get("cf_payment_id"),
                    payment.get("payment_amount"),
                    payment.get("payment_currency", "INR"),
                )
                if payment_result == "refunded":
                    return JsonResponse({"enabled": True, "status": "refunded", "orderStatus": order.status})
                if payment_result == "refund":
                    late_order = Order.objects.get(pk=order.pk)
                    _request_order_refund(late_order)
                    late_order.refresh_from_db()
                    return JsonResponse({
                        "enabled": True,
                        "status": "refund_pending",
                        "orderStatus": late_order.status,
                        "refundStatus": late_order.refund_status,
                    })
                if payment_result == "paid":
                    return JsonResponse({
                        "enabled": True,
                        "status": "success",
                        "orderStatus": Order.Status.PLACED,
                    })
        cashfree_status = str(cashfree_order.get("order_status", "pending")).lower()
        if cashfree_status == "active" and order.status != Order.Status.PAYMENT_PENDING:
            return JsonResponse({"enabled": True, "status": "failed", "orderStatus": order.status})
        if cashfree_status in {"expired", "terminated"}:
            if not _fail_pending_payment(order.pk, cashfree_status):
                # A successful webhook may have won the row lock.
                order.refresh_from_db()
                return JsonResponse({"enabled": True, "status": order.gateway_payment_status,
                                     "orderStatus": order.status})
            return JsonResponse({
                "enabled": True,
                "status": "failed",
                "orderStatus": Order.Status.PAYMENT_FAILED,
            })
        return JsonResponse({
            "enabled": True,
            "status": cashfree_status,
            "orderStatus": order.status,
            "paymentSessionId": (
                order.cashfree_payment_session_id
                if cashfree_status == "active"
                else ""
            ),
        })
    except RuntimeError as error:
        return _error(str(error), 502)


@csrf_exempt
@require_POST
def cashfree_webhook(request):
    if not settings.CASHFREE_ENABLED:
        return _error("Cashfree payments are not enabled.", 503)
    timestamp = request.headers.get("x-webhook-timestamp", "")
    signature = request.headers.get("x-webhook-signature", "")
    signed_payload = timestamp.encode("utf-8") + request.body
    expected = base64.b64encode(
        hmac.new(
            settings.CASHFREE_SECRET_KEY.encode("utf-8"),
            signed_payload,
            hashlib.sha256,
        ).digest()
    ).decode("ascii")
    if not timestamp or not signature or not hmac.compare_digest(expected, signature):
        return _error("Invalid Cashfree webhook signature.", 401)
    try:
        payload = json.loads(request.body.decode("utf-8"))
        data = payload.get("data", {})
        order_data = data.get("order", {})
        payment_data = data.get("payment", {})
    except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
        return _error("Invalid Cashfree webhook payload.")
    if payment_data.get("payment_status") == "SUCCESS":
        if str(order_data.get("order_id", "")).startswith("ads_"):
            from .ads import record
            if not record(order_data["order_id"], payment_data):
                return _error("Ad payment needs review.", 409)
            return JsonResponse({"received": True})
        if str(order_data.get("order_id", "")).startswith("daily_"):
            from .daily_payments import record
            if not record(order_data["order_id"], payment_data):
                return _error("Unable to match Daily payment.", 409)
            return JsonResponse({"received": True})
        payment_result = _mark_cashfree_order_paid(
            order_data.get("order_id"),
            payment_data.get("cf_payment_id"),
            payment_data.get("payment_amount"),
            payment_data.get("payment_currency", "INR"),
        )
        if not payment_result:
            return _error("Cashfree payment could not be matched to an order.", 409)
        if payment_result == "refund":
            late_order = Order.objects.get(cashfree_order_id=order_data.get("order_id"))
            _request_order_refund(late_order)
    return JsonResponse({"received": True})


def _restaurant_logo_url(restaurant):
    return restaurant.logo.url if restaurant.logo else ""


def _restaurant_for_request(request):
    role_error = _require_role(request, AccountProfile.Role.RESTAURANT)
    if role_error:
        return None, role_error
    try:
        restaurant = request.user.restaurant
        if not restaurant.approved:
            return None, _error("Restaurant is waiting for administrator approval.", 403)
        return restaurant, None
    except Restaurant.DoesNotExist:
        return None, _error("Restaurant profile is not configured.", 404)


def _restaurant_order_data(order):
    display_status = {
        Order.Status.PLACED: "pending",
        Order.Status.ACCEPTED: "confirmed",
        Order.Status.PREPARING: "preparing",
        Order.Status.READY_FOR_PICKUP: "ready",
        Order.Status.ASSIGNED: "assigned",
        Order.Status.PICKED_UP: "picked_up",
        Order.Status.OUT_FOR_DELIVERY: "on_the_way",
        Order.Status.COMPLETED: "completed",
        Order.Status.CANCELLED: "cancelled",
        Order.Status.PAYMENT_PENDING: "pending",
        Order.Status.PAID: "confirmed",
        Order.Status.PAYMENT_FAILED: "cancelled",
    }[order.status]
    return {
        "id": str(order.id),
        "orderNumber": _order_public_number(order),
        "dailyOrderNumber": order.daily_order_number,
        "date": timezone.localtime(order.created_at).strftime("%d %b %Y, %I:%M %p"),
        "status": display_status,
        "isToday": timezone.localdate(order.created_at) == timezone.localdate(),
        "rejectionReason": order.rejection_reason,
        "preparingMinutes": order.preparing_minutes,
        "acceptedAt": order.accepted_at.isoformat() if order.accepted_at else None,
        "refundStatus": order.refund_status,
        "orderType": order.order_type,
        "orderTypeText": "Restaurant pickup" if order.order_type == "pickup" else "Delivery",
        **_delivery_option_snapshot_data(order),
        "customerName": order.customer_name,
        "customerPhone": order.customer_phone,
        "address": order.delivery_address or "Customer will collect at restaurant",
        "restaurantLocation": (
            {
                "latitude": float(order.restaurant.latitude),
                "longitude": float(order.restaurant.longitude),
            }
            if order.restaurant.latitude is not None
            and order.restaurant.longitude is not None
            else None
        ),
        "deliveryCoordinates": (
            {
                "latitude": float(order.delivery_latitude),
                "longitude": float(order.delivery_longitude),
            }
            if order.delivery_latitude is not None
            and order.delivery_longitude is not None
            else None
        ),
        "deliveryLatitude": (
            float(order.delivery_latitude)
            if order.delivery_latitude is not None
            else None
        ),
        "deliveryLongitude": (
            float(order.delivery_longitude)
            if order.delivery_longitude is not None
            else None
        ),
        "paymentMethod": "Pay at restaurant" if order.order_type == "pickup" else "Pay on delivery",
        "total": float(order.customer_total),
        "items": [
            {
                "name": item.food_name,
                "quantity": float(item.quantity),
                "price": float(item.line_total),
                "variantId": item.variant_id,
                "addons": item.addons,
            }
            for item in order.items.all()
        ],
    }


def _request_order_refund(order):
    if order.gateway_payment_status != "success" or not order.cashfree_order_id:
        order.refund_status = "not_required"
        order.save(update_fields=["refund_status"])
        return
    if not settings.CASHFREE_ENABLED:
        order.refund_status = "manual_review"
        order.refund_error = "Cashfree is disabled; refund requires manual handling."
        order.save(update_fields=["refund_status", "refund_error"])
        return
    # Claim the refund before network I/O. A crashed worker can retry after two minutes.
    now = timezone.now()
    claimed = Order.objects.filter(pk=order.pk).filter(
        Q(refund_requested_at__isnull=True) | Q(refund_requested_at__lte=now - timedelta(minutes=2))
    ).exclude(refund_status__in=["success", "manual_review"]).update(
        refund_requested_at=now, refund_status="pending"
    )
    if not claimed:
        return
    order.refresh_from_db()
    refund_id = order.refund_id or f"rc{order.id.hex[:26]}01"
    try:
        create_refund = not bool(order.refund_id)
        if order.refund_id:
            refund_path = f"/orders/{order.cashfree_order_id}/refunds/{refund_id}"
            try:
                result = _cashfree_api("GET", refund_path)
            except CashfreeAPIError as error:
                if error.status_code != 404:
                    raise
                create_refund = True
            else:
                status = str(result.get("refund_status", "pending")).lower()
                if status == "failed" and order.refund_attempts < 2:
                    order.refund_attempts += 1
                    refund_id = f"rc{order.id.hex[:24]}{order.refund_attempts + 1:02d}"
                    create_refund = True
                elif status == "failed":
                    order.refund_status = "manual_review"
                    order.refund_error = "Cashfree rejected three refund attempts; review this order manually."
                    order.save(update_fields=["refund_status", "refund_error"])
                    return
                else:
                    order.refund_status = status[:16]
                    order.refund_error = ""
                    order.refund_requested_at = timezone.now()
                    order.save(update_fields=["refund_status", "refund_error", "refund_requested_at"])
                    return
        order.refund_id = refund_id
        order.refund_status = "pending"
        order.save(update_fields=["refund_id", "refund_status", "refund_attempts"])
        if create_refund:
            result = _cashfree_api(
                "POST",
                f"/orders/{order.cashfree_order_id}/refunds",
                {
                "refund_amount": float(order.gateway_amount),
                "refund_id": refund_id,
                "refund_note": f"Order {str(order.id)[:8]} cancelled: {order.rejection_reason or 'restaurant did not accept in time'}",
                "refund_speed": "STANDARD",
                },
            )
        order.refund_status = str(result.get("refund_status", "pending")).lower()[:16]
        order.refund_error = ""
        order.refund_requested_at = timezone.now()
        order.save(update_fields=["refund_id", "refund_status", "refund_error", "refund_requested_at"])
    except RuntimeError as error:
        order.refund_id = refund_id
        order.refund_status = "failed"
        order.refund_error = str(error)[:2000]
        order.save(update_fields=["refund_id", "refund_status", "refund_error"])
        logger.error("Refund initiation failed for order %s", order.pk)


@csrf_protect
@require_http_methods(["GET", "PUT"])
def restaurant_profile(request):
    restaurant, error = _restaurant_for_request(request)
    if error:
        return error
    if request.method == "PUT":
        try:
            data = _json_body(request)
        except ValueError as body_error:
            return _error(str(body_error))
        name = str(data.get("restaurantName", "")).strip()
        owner_name = str(data.get("ownerName", "")).strip()
        email = str(data.get("email", "")).strip().lower()
        phone = str(data.get("phone", "")).strip()
        address = str(data.get("address", "")).strip()
        nearby_landmark = str(data.get("nearbyLandmark", "")).strip()
        market = str(data.get("market", "")).strip()
        city = str(data.get("city", "")).strip()
        pincode = str(data.get("pincode", "")).strip()
        coordinates_supplied = "latitude" in data or "longitude" in data
        try:
            latitude, longitude = _coordinates_from_data(data)
        except ValueError as coordinate_error:
            return _error(str(coordinate_error))
        if not name or not owner_name or not phone or not address or not city or not pincode:
            return _error(
                "Restaurant name, owner, phone, address, city, and PIN code are required."
            )
        if len(name) > 160 or len(phone) > 30 or len(address) > 2000:
            return _error("Restaurant profile fields are too long.")
        if len(city) > 100 or len(nearby_landmark) > 160 or len(market) > 160:
            return _error("Restaurant location details are too long.")
        if len(pincode) != 6 or not pincode.isdigit():
            return _error("Enter a valid 6-digit restaurant PIN code.")
        try:
            validate_email(email)
        except ValidationError:
            return _error("Enter a valid account email address.")
        user_model = get_user_model()
        if user_model.objects.filter(email__iexact=email).exclude(
            pk=request.user.pk
        ).exists():
            return _error("This email address is already in use.", 409)
        restaurant.name = name
        restaurant.owner_name = owner_name
        restaurant.email = email
        restaurant.phone = phone
        restaurant.address = address
        restaurant.nearby_landmark = nearby_landmark
        restaurant.market = market
        restaurant.city = city
        restaurant.pincode = pincode
        if coordinates_supplied:
            restaurant.latitude = latitude
            restaurant.longitude = longitude
        request.user.email = email
        request.user.username = email
        request.user.first_name = owner_name
        with transaction.atomic():
            request.user.save(update_fields=["email", "username", "first_name"])
            restaurant.save()
    return JsonResponse(
        {
            "id": restaurant.id,
            "name": restaurant.name,
            "restaurantName": restaurant.name,
            "ownerName": restaurant.owner_name,
            "email": restaurant.email,
            "phone": restaurant.phone,
            "address": restaurant.address,
            "nearbyLandmark": restaurant.nearby_landmark,
            "market": restaurant.market,
            "logo": _restaurant_logo_url(restaurant),
            "approved": restaurant.approved,
            "acceptOrders": restaurant.accepting_orders,
            "openNow": restaurant.accepts_orders_now(),
            "openingHoursEnabled": restaurant.opening_hours_enabled,
            "opensAt": restaurant.opens_at.strftime("%H:%M") if restaurant.opens_at else "",
            "closesAt": restaurant.closes_at.strftime("%H:%M") if restaurant.closes_at else "",
            "city": restaurant.city,
            "pincode": restaurant.pincode,
            "latitude": (
                float(restaurant.latitude)
                if restaurant.latitude is not None
                else None
            ),
            "longitude": (
                float(restaurant.longitude)
                if restaurant.longitude is not None
                else None
            ),
        }
    )


@csrf_protect
@require_http_methods(["PUT", "POST"])
def restaurant_profile_logo(request):
    restaurant, error = _restaurant_for_request(request)
    if error:
        return error
    if request.method == "PUT" and request.content_type == "multipart/form-data":
        _, files = MultiPartParser(request.META, request, request.upload_handlers).parse()
    else:
        files = request.FILES
    uploaded = files.get("logo")
    if uploaded is None:
        return _error("Choose an image file.")
    if uploaded.size <= 0 or uploaded.size > 3 * 1024 * 1024:
        return _error("Logo image must be smaller than 3 MB.")
    extension = uploaded.name.rsplit(".", 1)[-1].lower() if "." in uploaded.name else ""
    signature = uploaded.read(12)
    uploaded.seek(0)
    signatures = {
        "png": signature.startswith(b"\x89PNG\r\n\x1a\n"),
        "jpg": signature.startswith(b"\xff\xd8\xff"),
        "jpeg": signature.startswith(b"\xff\xd8\xff"),
        "gif": signature[:6] in {b"GIF87a", b"GIF89a"},
        "webp": signature.startswith(b"RIFF") and signature[8:12] == b"WEBP",
    }
    valid_signature = signatures.get(extension, False)
    if not valid_signature:
        return _error("Logo must be a valid PNG, JPEG, GIF, or WebP image.")
    normalized = compress_upload(uploaded, max_dimension=512)
    if normalized is None:
        return _error("Logo image could not be processed.")
    old_logo_name = restaurant.logo.name if restaurant.logo else ""
    restaurant.logo.save(normalized.name, normalized, save=False)
    restaurant.save(update_fields=["logo"])
    if old_logo_name and old_logo_name != restaurant.logo.name:
        try:
            restaurant.logo.storage.delete(old_logo_name)
        except Exception:
            logger.exception("Could not delete replaced restaurant logo %s", old_logo_name)
    return JsonResponse({"logo": _restaurant_logo_url(restaurant)})


@csrf_protect
@require_http_methods(["GET", "PUT"])
def restaurant_settings(request):
    restaurant, error = _restaurant_for_request(request)
    if error:
        return error
    if request.method == "GET":
        return JsonResponse(
            {
                "acceptOrders": restaurant.accepting_orders,
                "openingHoursEnabled": restaurant.opening_hours_enabled,
                "opensAt": restaurant.opens_at.strftime("%H:%M") if restaurant.opens_at else "",
                "closesAt": restaurant.closes_at.strftime("%H:%M") if restaurant.closes_at else "",
                "orderNotifications": restaurant.order_notifications,
                "orderSound": restaurant.order_sound,
                "email": request.user.email,
            }
        )
    try:
        data = _json_body(request)
    except ValueError as body_error:
        return _error(str(body_error))
    email = str(data.get("email", request.user.email)).strip().lower()
    try:
        validate_email(email)
    except ValidationError:
        return _error("Enter a valid account email address.")
    if get_user_model().objects.filter(email__iexact=email).exclude(
        pk=request.user.pk
    ).exists():
        return _error("This email address is already in use.", 409)
    new_password = str(data.get("newPassword", ""))
    if new_password:
        current_password = str(data.get("currentPassword", ""))
        if not request.user.check_password(current_password):
            return _error("Current password is incorrect.", 403)
        try:
            validate_password(new_password, user=request.user)
        except ValidationError as validation_error:
            return _error(" ".join(validation_error.messages))
        request.user.set_password(new_password)
    request.user.email = email
    request.user.username = email
    restaurant.email = email
    for key in ("acceptOrders", "orderNotifications", "orderSound", "openingHoursEnabled"):
        if key in data and not isinstance(data[key], bool):
            return _error(f"{key} must be true or false.")
    restaurant.accepting_orders = data.get("acceptOrders", restaurant.accepting_orders)
    restaurant.order_notifications = data.get("orderNotifications", True)
    restaurant.order_sound = data.get("orderSound", True)
    if "openingHoursEnabled" in data:
        enabled = data["openingHoursEnabled"]
        if enabled:
            try:
                opens_at = datetime.strptime(str(data.get("opensAt", "")), "%H:%M").time()
                closes_at = datetime.strptime(str(data.get("closesAt", "")), "%H:%M").time()
            except ValueError:
                return _error("Opening and closing times are required in HH:MM format.")
            restaurant.opening_hours_enabled = True
            restaurant.opens_at = opens_at
            restaurant.closes_at = closes_at
        else:
            restaurant.opening_hours_enabled = False
    with transaction.atomic():
        request.user.save()
        restaurant.save(
            update_fields=[
                "email",
                "accepting_orders",
                "opening_hours_enabled",
                "opens_at",
                "closes_at",
                "order_notifications",
                "order_sound",
            ]
        )
    if new_password:
        from django.contrib.auth import update_session_auth_hash

        update_session_auth_hash(request, request.user)
    return JsonResponse({"message": "Restaurant settings updated."})
@require_GET
def restaurant_dashboard(request):
    restaurant, error = _restaurant_for_request(request)
    if error:
        return error
    orders = Order.objects.filter(restaurant=restaurant)
    start, end = _day_bounds(timezone.localdate())
    totals = orders.aggregate(
        total=Count("pk"),
        pending=Count("pk", filter=Q(status=Order.Status.PLACED)),
        completed=Count("pk", filter=Q(status=Order.Status.COMPLETED)),
        earnings=Sum("restaurant_payout", filter=Q(
            status=Order.Status.COMPLETED, created_at__gte=start, created_at__lt=end
        ), default=0),
    )
    return JsonResponse({
        "totalProducts": restaurant.foods.filter(archived=False).count(),
        "totalOrders": totals["total"],
        "pendingOrders": totals["pending"],
        "completedOrders": totals["completed"],
        "todaysEarning": float(totals["earnings"]),
        "notificationCount": totals["pending"],
    })


def _day_bounds(day):
    start = timezone.make_aware(datetime.combine(day, datetime.min.time()))
    return start, start + timedelta(days=1)


@require_GET
def restaurant_reports(request):
    restaurant, error = _restaurant_for_request(request)
    if error:
        return error
    today = timezone.localdate()
    try:
        start_date = date.fromisoformat(request.GET.get("startDate", (today - timedelta(days=6)).isoformat()))
        end_date = date.fromisoformat(request.GET.get("endDate", today.isoformat()))
    except ValueError:
        return _error("Choose valid report dates in YYYY-MM-DD format.")
    if end_date < start_date:
        return _error("End date must be on or after the start date.")
    if (end_date - start_date).days > 366:
        return _error("Choose a date range of 367 days or less.")
    orders = Order.objects.filter(
        restaurant=restaurant,
        created_at__gte=_day_bounds(start_date)[0],
        created_at__lt=_day_bounds(end_date)[1],
    ).exclude(status__in=[Order.Status.PAYMENT_PENDING, Order.Status.PAYMENT_FAILED]).order_by("-created_at")
    completed = orders.filter(status=Order.Status.COMPLETED)
    totals = completed.aggregate(sales=Sum("item_total"), count=Count("pk"))
    report_meta = {}
    report_rows = orders.only("id", "daily_order_number", "customer_name", "created_at", "item_total")
    if "page" in request.GET and request.GET.get("format", "").lower() not in ("pdf", "csv"):
        report_rows, report_meta = _page(request, report_rows.order_by("-created_at", "-pk"), 25)
    else:
        report_rows = report_rows.iterator(chunk_size=500)
    rows = [
        {
            "orderNumber": _order_public_number(order),
            "dailyOrderNumber": order.daily_order_number,
            "customerName": order.customer_name,
            "date": timezone.localtime(order.created_at).strftime("%Y-%m-%d %H:%M"),
            "itemSales": float(order.item_total),
        }
        for order in report_rows
    ]
    output_format = request.GET.get("format", "").lower()
    if output_format == "pdf":
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

        pdf_buffer = BytesIO()
        document = SimpleDocTemplate(
            pdf_buffer,
            pagesize=A4,
            rightMargin=18 * mm,
            leftMargin=18 * mm,
            topMargin=18 * mm,
            bottomMargin=18 * mm,
            title=f"Ramjicart order report {start_date} to {end_date}",
        )
        styles = getSampleStyleSheet()
        content = [
            Paragraph("Ramjicart Order Report", styles["Title"]),
            Paragraph(f"Date range: {start_date:%d-%m-%Y} to {end_date:%d-%m-%Y}", styles["Normal"]),
            Spacer(1, 8 * mm),
        ]
        summary_table = Table(
            [["Orders", str(len(rows)), "Completed", str(totals["count"]), "Item sales", f"Rs. {float(totals['sales'] or 0):.2f}"]],
            colWidths=[22 * mm, 18 * mm, 28 * mm, 18 * mm, 25 * mm, 32 * mm],
        )
        summary_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f1f8f4")),
            ("TEXTCOLOR", (0, 0), (-1, -1), colors.HexColor("#172033")),
            ("FONTNAME", (0, 0), (-1, -1), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 9),
            ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#dce8e1")),
            ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.white),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 9),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 9),
        ]))
        content.extend([summary_table, Spacer(1, 8 * mm)])
        table_data = [["Order", "Name", "Date", "Item sales"]]
        table_data.extend([[row["orderNumber"], row["customerName"], row["date"], f"Rs. {row['itemSales']:.2f}"] for row in rows])
        report_table = Table(table_data, colWidths=[35 * mm, 45 * mm, 65 * mm, 35 * mm], repeatRows=1)
        report_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#198754")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 9),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#dce2df")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f7faf8")]),
            ("ALIGN", (-1, 1), (-1, -1), "RIGHT"),
            ("TOPPADDING", (0, 0), (-1, -1), 7),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ]))
        content.append(report_table)
        document.build(content)
        response = HttpResponse(pdf_buffer.getvalue(), content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="ramjicart-order-report-{start_date}-{end_date}.pdf"'
        return response
    if output_format == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="ramjicart-report-{start_date}-{end_date}.csv"'
        response.write("\ufeff")
        writer = csv.writer(response)
        writer.writerow(["Order", "Name", "Date", "Item sales"])
        for row in rows:
            values = [row[key] for key in ("orderNumber", "customerName", "date", "itemSales")]
            writer.writerow([f"'{value}" if isinstance(value, str) and value[:1] in "=+-@" else value for value in values])
        return response
    return JsonResponse({
        "startDate": start_date.isoformat(),
        "endDate": end_date.isoformat(),
        **report_meta,
        "orderCount": orders.count() if report_meta else len(rows),
        "completedOrders": totals["count"],
        "itemSales": float(totals["sales"] or 0),
        "orders": rows,
    })


def _product_payload(food, request=None):
    return {
        "id": food.id,
        "name": food.name,
        "category": food.category.name if food.category else "",
        "categoryId": food.category_id,
        "description": food.description,
        "image": _food_image_url(food, request),
        "images": _food_images_payload(food, request),
        "price": float(food.price),
        "available": food.available,
        "stockQuantity": food.stock_quantity,
        "variants": food.variants,
        "quantityUnit": food.quantity_unit,
        "addons": food.addons,
    }


def _product_uploads(request, file_collection=None):
    file_collection = file_collection or request.FILES
    uploaded_files = file_collection.getlist("productImageFiles")
    replace_cover = False
    if not uploaded_files:
        legacy_upload = file_collection.get("productImageFile")
        uploaded_files = [legacy_upload] if legacy_upload else []
        replace_cover = bool(legacy_upload)
    if len(uploaded_files) > settings.MAX_FOOD_IMAGES:
        return None, f"Choose no more than {settings.MAX_FOOD_IMAGES} product photos.", replace_cover
    normalized_files = []
    for uploaded in uploaded_files:
        upload_error = _product_image_upload_error(uploaded)
        if upload_error:
            return None, upload_error, replace_cover
        normalized = compress_upload(uploaded)
        if normalized is None:
            return None, "Product image could not be processed.", replace_cover
        normalized_files.append(normalized)
    return normalized_files, None, replace_cover


def _parse_image_ids(value, label):
    if value in (None, ""):
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            value = [item.strip() for item in value.split(",") if item.strip()]
    if not isinstance(value, list):
        raise ValueError(f"{label} must be a list.")
    result = []
    for image_id in value:
        if image_id == "legacy":
            if "legacy" in result:
                raise ValueError(f"{label} contains a duplicate photo id.")
            result.append("legacy")
            continue
        try:
            parsed = int(image_id)
        except (TypeError, ValueError):
            raise ValueError(f"{label} contains an invalid photo id.")
        if parsed <= 0 or parsed in result:
            raise ValueError(f"{label} contains an invalid photo id.")
        result.append(parsed)
    return result


def _parse_image_order(value):
    if value in (None, ""):
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            raise ValueError("Photo order must be a JSON list.")
    if not isinstance(value, list):
        raise ValueError("Photo order must be a list.")
    normalized = []
    for value_id in value:
        value_id = str(value_id)
        if value_id == "legacy" or (
            value_id.startswith("new:")
            and value_id[4:].isdigit()
        ):
            normalized.append(value_id)
            continue
        try:
            parsed = int(value_id)
        except ValueError:
            raise ValueError("Photo order contains an invalid photo id.")
        if parsed <= 0:
            raise ValueError("Photo order contains an invalid photo id.")
        normalized.append(str(parsed))
    if len(normalized) != len(set(normalized)):
        raise ValueError("Photo order contains duplicate photo ids.")
    return normalized


def _apply_food_images(
    food,
    uploads,
    remove_ids,
    image_order=None,
    replacement_url=None,
    replace_cover=False,
):
    existing = list(food.images.all())
    existing_by_id = {image.id: image for image in existing}
    legacy_file = bool(food.image_file and not existing)
    legacy_cover = bool((food.image_file or food.image) and not existing)
    remove_set = set(remove_ids)
    if "legacy" in remove_set and not legacy_cover:
        return _error("The selected legacy photo no longer exists.")
    unknown_ids = remove_set.difference({"legacy"}, existing_by_id)
    if unknown_ids:
        return _error("One or more selected photos no longer exist.")
    if replacement_url is not None:
        remove_set.update(existing_by_id)
        if legacy_file:
            remove_set.add("legacy")
    elif replace_cover and uploads:
        if existing:
            remove_set.add(existing[0].id)
        elif legacy_cover:
            remove_set.add("legacy")
    remaining_count = len(existing) - len(remove_set.intersection(existing_by_id))
    if legacy_cover and "legacy" not in remove_set:
        remaining_count += 1
    if remaining_count + len(uploads) > settings.MAX_FOOD_IMAGES:
        return _error(f"A product can have at most {settings.MAX_FOOD_IMAGES} photos.")

    old_cover_name = food.image_file.name if food.image_file else ""
    image_storage = food._meta.get_field("image_file").storage
    for image_id in remove_set.intersection(existing_by_id):
        existing_by_id[image_id].delete()

    if legacy_file and "legacy" not in remove_set and uploads:
        legacy_image = FoodImage.objects.create(
            food=food,
            image_file=food.image_file.name,
            position=0,
        )
        existing.append(legacy_image)
    elif legacy_cover and "legacy" in remove_set:
        food.image_file = None
        food.image = ""
        if old_cover_name:
            try:
                image_storage.delete(old_cover_name)
            except Exception:
                logger.exception("Could not delete legacy product image %s", old_cover_name)

    if replacement_url is not None:
        food.image = replacement_url
        food.image_file = None
        if old_cover_name:
            try:
                image_storage.delete(old_cover_name)
            except Exception:
                logger.exception("Could not delete replaced product image %s", old_cover_name)

    current_images = list(food.images.order_by("position", "id"))
    new_images = []
    for index, uploaded in enumerate(uploads):
        image = FoodImage(food=food, position=len(current_images) + index)
        image.image_file.save(uploaded.name, uploaded, save=False)
        image.save()
        new_images.append(image)

    all_images = (
        new_images + current_images
        if replace_cover and uploads
        else current_images + new_images
    )
    if image_order is not None and all_images:
        image_by_key = {str(image.id): image for image in all_images}
        if legacy_file and "legacy" not in remove_set and existing:
            image_by_key["legacy"] = existing[0]
        for index, image in enumerate(new_images):
            image_by_key[f"new:{index}"] = image
        ordered = []
        for image_key in image_order:
            image = image_by_key.get(image_key)
            if image and image not in ordered:
                ordered.append(image)
        ordered.extend(image for image in all_images if image not in ordered)
        all_images = ordered

    for position, image in enumerate(all_images):
        if image.position != position:
            image.position = position
            image.save(update_fields=["position"])
    if all_images:
        food.image_file = all_images[0].image_file.name
    elif remove_set or replacement_url is not None:
        food.image_file = None
    if replacement_url is not None:
        food.image = replacement_url
    food.save(update_fields=["image_file", "image"])
    return None


def _refresh_product_payload(food_id, request):
    food = Food.objects.select_related("category").prefetch_related("images").get(pk=food_id)
    return _product_payload(food, request)


def _parse_menu_options(value, label, allow_empty=True):
    if value in (None, ""):
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            parsed = []
            for line in value.splitlines():
                if not line.strip():
                    continue
                if ":" not in line:
                    raise ValueError(f"{label}: use Name:Price on each line.")
                name, price = line.rsplit(":", 1)
                parsed.append({"name": name.strip(), "price": price.strip()})
            value = parsed
    if not isinstance(value, list) or len(value) > 20:
        raise ValueError(f"{label} must contain at most 20 options.")
    result = []
    names = set()
    for option in value:
        if not isinstance(option, dict):
            raise ValueError(f"Each {label.lower()} option must have a name and price.")
        name = str(option.get("name", "")).strip()
        try:
            price = Decimal(str(option.get("price", "")))
        except (InvalidOperation, TypeError):
            raise ValueError(f"Enter a valid price for each {label.lower()} option.")
        if not name or len(name) > 80 or not price.is_finite() or price < 0:
            raise ValueError(f"Each {label.lower()} option needs a name and a non-negative price.")
        if name.casefold() in names:
            raise ValueError(f"{label} names must be unique.")
        names.add(name.casefold())
        option_id = str(option.get("id", "")).strip() or str(uuid.uuid4())
        if len(option_id) > 80:
            raise ValueError(f"{label} option id is too long.")
        result.append(
            {"id": option_id, "name": name, "price": str(money(price))}
        )
    return result


def _product_image_upload_error(uploaded):
    if uploaded.size <= 0 or uploaded.size > 3 * 1024 * 1024:
        return "Product image must be smaller than 3 MB."
    extension = uploaded.name.rsplit(".", 1)[-1].lower() if "." in uploaded.name else ""
    signature = uploaded.read(12)
    uploaded.seek(0)
    signatures = {
        "png": signature.startswith(b"\x89PNG\r\n\x1a\n"),
        "jpg": signature.startswith(b"\xff\xd8\xff"),
        "jpeg": signature.startswith(b"\xff\xd8\xff"),
        "gif": signature[:6] in {b"GIF87a", b"GIF89a"},
        "webp": signature.startswith(b"RIFF") and signature[8:12] == b"WEBP",
    }
    if not signatures.get(extension, False):
        return "Product image must be a valid PNG, JPEG, GIF, or WebP image."
    return None


@csrf_protect
@require_http_methods(["GET", "POST"])
def restaurant_products(request):
    restaurant, error = _restaurant_for_request(request)
    if error:
        return error
    if request.method == "GET":
        products = restaurant.foods.filter(archived=False).select_related("category").prefetch_related("images").order_by("name")
        return JsonResponse([_product_payload(food, request) for food in products], safe=False)
    try:
        data = _json_body(request) if request.content_type == "application/json" else request.POST
    except ValueError as error:
        return _error(str(error))
    client_request_id = str(
        data.get("clientRequestId", data.get("client_request_id", ""))
    ).strip() or None
    if client_request_id and len(client_request_id) > 64:
        return _error("clientRequestId must be 64 characters or fewer.")
    if client_request_id:
        previous = restaurant.foods.select_related("category").prefetch_related(
            "images"
        ).filter(client_request_id=client_request_id).first()
        if previous:
            return JsonResponse(_product_payload(previous, request))

    name = data.get("productName", "").strip()
    category_name = data.get("productCategory", "").strip()
    quantity_unit = data.get("quantityUnit", "").strip()
    description = data.get("productDescription", "").strip()
    image = data.get("productImage", "").strip()
    uploaded_images, upload_error, _replace_cover = _product_uploads(request)
    if upload_error:
        return _error(upload_error)
    raw_stock = data.get("stockQuantity")
    raw_stock = "" if raw_stock is None else str(raw_stock).strip()
    try:
        stock_quantity = Decimal(raw_stock) if raw_stock else None
        if stock_quantity is not None and (not stock_quantity.is_finite() or stock_quantity < 0 or stock_quantity != stock_quantity.quantize(Decimal("0.01"))):
            raise ValueError
    except (TypeError, ValueError, InvalidOperation):
        return _error("Stock must be non-negative with at most two decimal places.")
    try:
        variants = _parse_menu_options(data.get("variants", ""), "Variants")
        addons = _parse_menu_options(data.get("addons", ""), "Add-ons")
    except ValueError as error:
        return _error(str(error))
    try:
        price = Decimal(data.get("productPrice", ""))
    except (InvalidOperation, TypeError):
        return _error("Enter a valid product price.")
    if not name or len(name) > 160 or not category_name or len(description) > 2000:
        return _error("Enter a product name, category, and a description under 2000 characters.")
    if quantity_unit not in {"kg", "piece"}:
        return _error("Choose kg or piece as the quantity unit.")
    if quantity_unit == "piece" and stock_quantity is not None and stock_quantity != stock_quantity.to_integral_value():
        return _error("Piece stock must be a whole number.")
    if not price.is_finite() or price <= 0:
        return _error("Product price must be greater than zero.")
    if image and not uploaded_images:
        try:
            URLValidator(schemes=["http", "https"])(image)
        except ValidationError:
            return _error("Product image must be a valid HTTP or HTTPS URL.")
    try:
        with transaction.atomic():
            if client_request_id:
                previous = restaurant.foods.select_related("category").prefetch_related(
                    "images"
                ).filter(client_request_id=client_request_id).first()
                if previous:
                    return JsonResponse(_product_payload(previous, request))
            category = Category.objects.filter(name__iexact=category_name).first()
            if category is None:
                category = Category.objects.create(name=category_name)
            food = Food(
                restaurant=restaurant,
                category=category,
                name=name,
                description=description,
                image=image,
                price=price,
                stock_quantity=stock_quantity,
                available=stock_quantity != 0,
                variants=variants,
                quantity_unit=quantity_unit,
                addons=addons,
                client_request_id=client_request_id,
            )
            try:
                food.full_clean()
            except ValidationError as validation_error:
                return _error("; ".join(validation_error.messages))
            food.save()
            image_error = _apply_food_images(food, uploaded_images, [])
            if image_error:
                transaction.set_rollback(True)
                return image_error
    except IntegrityError:
        if client_request_id:
            previous = restaurant.foods.select_related("category").prefetch_related(
                "images"
            ).filter(client_request_id=client_request_id).first()
            if previous:
                return JsonResponse(_product_payload(previous, request))
        raise
    return JsonResponse(_refresh_product_payload(food.id, request), status=201)


@csrf_protect
@require_http_methods(["PUT", "DELETE"])
def restaurant_product_detail(request, food_id):
    restaurant, error = _restaurant_for_request(request)
    if error:
        return error
    food = get_object_or_404(
        Food.objects.select_related("category").prefetch_related("images"),
        id=food_id,
        archived=False,
        restaurant=restaurant,
    )
    if request.method == "DELETE":
        with transaction.atomic():
            food = get_object_or_404(Food.objects.select_for_update(),
                                     pk=food.pk, restaurant=restaurant, archived=False)
            from .models import DailyPlan, DailySubscription
            live = DailySubscription.objects.filter(
                plan__food__restaurant=restaurant, state__in=["pending", "active", "packing", "out"]
            )
            if live.filter(Q(plan__food=food) | Q(extra__id=food.pk)).exists():
                return _error("This item is still needed for Daily deliveries.", 409)
            has_plan = DailyPlan.objects.filter(food=food).update(enabled=False)
            if has_plan or OrderItem.objects.filter(food=food).exists():
                food.available = False
                food.archived = True
                food.save(update_fields=["available", "archived"])
                return JsonResponse({"archived": True, "message": "Removed from menu. Past orders are unchanged."})
            food.delete()
            return JsonResponse({"archived": False, "message": "Product deleted."})
    try:
        if request.content_type == "application/json":
            data = _json_body(request)
            uploaded_files = request.FILES
        elif request.content_type == "multipart/form-data":
            data, uploaded_files = MultiPartParser(
                request.META, request, request.upload_handlers
            ).parse()
        else:
            data = request.POST
            uploaded_files = request.FILES
    except ValueError as error:
        return _error(str(error))
    name = str(data.get("name", food.name)).strip()
    description = str(data.get("description", food.description)).strip()
    image = str(data.get("image", food.image)).strip()
    uploaded_images, upload_error, replace_cover = _product_uploads(
        request, uploaded_files
    )
    if upload_error:
        return _error(upload_error)
    if not name or len(name) > 160 or len(description) > 2000:
        return _error("Product name and description are required and within the allowed length.")
    if image and not uploaded_images:
        try:
            URLValidator(schemes=["http", "https"])(image)
        except ValidationError:
            return _error("Product image must be a valid HTTP or HTTPS URL.")
    try:
        price = Decimal(str(data.get("price", food.price)))
        if not price.is_finite() or price <= 0:
            raise InvalidOperation
    except (InvalidOperation, TypeError):
        return _error("Product price must be greater than zero.")
    category = food.category
    if "categoryId" in data:
        category = get_object_or_404(Category, id=data["categoryId"], is_active=True)
    original_stock = food.stock_quantity
    stock_quantity = food.stock_quantity
    if "stockQuantity" in data:
        try:
            raw_stock = data["stockQuantity"]
            stock_quantity = Decimal(str(raw_stock)) if raw_stock not in (None, "") else None
            if stock_quantity is not None and (not stock_quantity.is_finite() or stock_quantity < 0 or stock_quantity != stock_quantity.quantize(Decimal("0.01"))):
                raise ValueError
        except (TypeError, ValueError, InvalidOperation):
            return _error("Stock must be non-negative with at most two decimal places.")
    try:
        variants = _parse_menu_options(data.get("variants", food.variants), "Variants")
        addons = _parse_menu_options(data.get("addons", food.addons), "Add-ons")
    except ValueError as error:
        return _error(str(error))
    try:
        remove_image_ids = _parse_image_ids(data.get("removeImageIds", ""), "removeImageIds")
        image_order = _parse_image_order(data.get("imageOrder"))
    except ValueError as error:
        return _error(str(error))
    food.name = name
    food.description = description
    if uploaded_images and "image" in data and image:
        food.image = image
    food.price = price
    food.category = category
    quantity_unit = str(data.get("quantityUnit", food.quantity_unit))
    if quantity_unit not in {"kg", "piece"}:
        return _error("Choose kg or piece as the quantity unit.")
    if quantity_unit == "piece" and stock_quantity is not None and stock_quantity != stock_quantity.to_integral_value():
        return _error("Piece stock must be a whole number.")
    food.quantity_unit = quantity_unit
    if "available" in data and not isinstance(data["available"], bool):
        return _error("Availability must be true or false.")
    food.stock_quantity = stock_quantity
    food.available = data.get("available", food.available)
    if food.stock_quantity == 0:
        if data.get("available") is True:
            return _error("Set stock above zero before marking this product available.")
        food.available = False
    food.variants = variants
    food.addons = addons
    try:
        food.full_clean()
    except ValidationError as error:
        return _error(" ".join(error.messages))
    replacement_url = image if "image" in data and not uploaded_images else None
    with transaction.atomic():
        current = get_object_or_404(Food.objects.select_for_update(), pk=food.pk, archived=False)
        if current.name != food.name or current.variants != food.variants or current.addons != food.addons:
            from .models import DailySubscription
            if DailySubscription.objects.filter(plan__food=food, state__in=["pending", "active", "packing", "out"]).exists():
                return _error("Create a separate product for changes to an active Daily pack.", 409)
        if current.stock_quantity != original_stock:
            return _error("Stock changed while editing. Refresh this product.", 409)
        image_error = _apply_food_images(
            food,
            uploaded_images,
            remove_image_ids,
            image_order=image_order,
            replacement_url=replacement_url,
            replace_cover=replace_cover,
        )
        if image_error:
            transaction.set_rollback(True)
            return image_error
        food.save()
    return JsonResponse(_refresh_product_payload(food.id, request))


@csrf_protect
@require_http_methods(["DELETE"])
def restaurant_product_image_detail(request, food_id, image_id):
    restaurant, error = _restaurant_for_request(request)
    if error:
        return error
    food = get_object_or_404(
        Food.objects.select_related("category").prefetch_related("images"),
        id=food_id,
        archived=False,
        restaurant=restaurant,
    )
    image = get_object_or_404(FoodImage, id=image_id, food=food)
    image.delete()
    for position, remaining in enumerate(food.images.order_by("position", "id")):
        if remaining.position != position:
            remaining.position = position
            remaining.save(update_fields=["position"])
    cover = food.images.order_by("position", "id").first()
    food.image_file = cover.image_file.name if cover else None
    food.save(update_fields=["image_file"])
    return JsonResponse(_product_payload(
        Food.objects.select_related("category").prefetch_related("images").get(pk=food.id),
        request,
    ))


def restaurant_orders(request):
    restaurant, error = _restaurant_for_request(request)
    if error:
        return error
    orders = (
        Order.objects.filter(restaurant=restaurant)
        .exclude(status__in=[Order.Status.PAYMENT_PENDING, Order.Status.PAYMENT_FAILED])
        .prefetch_related("items")
        .order_by("-created_at")
    )
    result = {}
    if "page" in request.GET:
        archived = Q(status__in=[Order.Status.COMPLETED, Order.Status.CANCELLED])
        start, end = _day_bounds(timezone.localdate())
        result["stats"] = orders.aggregate(
            total=Count("pk"), completed=Count("pk", filter=Q(status=Order.Status.COMPLETED)),
            today=Count("pk", filter=Q(created_at__gte=start, created_at__lt=end)),
        )
        # Search the entire archive, never filter active orders out of the notification feed.
        archive = orders.filter(archived)
        status = request.GET.get("historyStatus", "all")
        if status != "all":
            archive = archive.filter(status=status)
        search = request.GET.get("historySearch", "").strip()[:160]
        if search:
            match = Q(public_id__icontains=search) | Q(day_number__icontains=search)
            if request.GET.get("includeCustomer") == "1":
                match |= Q(customer_name__icontains=search)
            archive = archive.annotate(
                public_id=Substr(Cast("pk", CharField()), 1, 8),
                day_number=Cast("daily_order_number", CharField()),
            ).filter(match)
        history, meta = _page(request, archive.order_by("-created_at", "-pk").values_list("pk", flat=True), 20)
        result.update(meta)
        orders = orders.filter(~archived | Q(pk__in=history)).order_by("-created_at", "-pk")
    if "revision" in request.GET:
        # Track mutable order state without loading every line item on idle polls.
        fields = ("pk", "status", "preparing_minutes", "accepted_at", "refund_status", "rejection_reason")
        digest = hashlib.sha256(str((restaurant.pk, timezone.localdate(), restaurant.latitude,
                                     restaurant.longitude)).encode())
        digest.update(repr(result).encode())
        for row in orders.prefetch_related(None).order_by("pk").values_list(*fields).iterator():
            digest.update(repr(row).encode())
        result["revision"] = digest.hexdigest()
        if result["revision"] == request.GET["revision"]:
            return JsonResponse(dict(result, unchanged=True))
    result["orders"] = [_restaurant_order_data(order) for order in orders.select_related("restaurant")]
    return JsonResponse(result)


@csrf_protect
@require_http_methods(["PUT", "POST"])
def restaurant_update_order(request, order_id):
    restaurant, error = _restaurant_for_request(request)
    if error:
        return error
    order = get_object_or_404(Order, id=order_id, restaurant=restaurant)
    try:
        data = _json_body(request)
        requested_status = str(data.get("status", "")).lower()
    except ValueError as body_error:
        return _error(str(body_error))
    transitions = {
        "confirmed": (Order.Status.PLACED, Order.Status.ACCEPTED),
        "accepted": (Order.Status.PLACED, Order.Status.ACCEPTED),
        "preparing": (Order.Status.ACCEPTED, Order.Status.PREPARING),
        "ready": (Order.Status.PREPARING, Order.Status.READY_FOR_PICKUP),
        "cancelled": (Order.Status.PLACED, Order.Status.CANCELLED),
        "rejected": (Order.Status.PLACED, Order.Status.CANCELLED),
    }
    transition = transitions.get(requested_status)
    if transition is None:
        return _error("Unsupported restaurant order action.")
    allowed_current, new_status = transition
    if order.status != allowed_current:
        return _error("This order can no longer be changed to that status.", 409)
    if requested_status in {"cancelled", "rejected"}:
        reason = str(data.get("reason", "")).strip()
        if requested_status == "rejected" and len(reason) < 4:
            return _error("A short reason is required to reject an order.")
        if len(reason) > 300:
            return _error("Rejection reason must be 300 characters or fewer.")
        order.rejection_reason = reason or "Restaurant cancelled before acceptance."
    if new_status == Order.Status.ACCEPTED:
        order.accepted_at = timezone.now()
    order.status = new_status
    update_fields = ["status"]
    if order.rejection_reason:
        update_fields.append("rejection_reason")
    if new_status == Order.Status.ACCEPTED:
        update_fields.append("accepted_at")
    with transaction.atomic():
        locked = Order.objects.select_for_update().get(pk=order.pk)
        if locked.status != allowed_current:
            return _error("Order status changed. Refresh and try again.", 409)
        if new_status == Order.Status.CANCELLED and locked.gateway_payment_status == "success":
            order.refund_status = "pending"
            update_fields.append("refund_status")
        order.save(update_fields=update_fields)
        if new_status == Order.Status.CANCELLED:
            _restore_order_stock(order)
    if new_status == Order.Status.CANCELLED:
        _request_order_refund(order)
    return JsonResponse(
        {
            "message": f"Order status changed to {order.get_status_display()}.",
            "order": _restaurant_order_data(order),
        }
    )


@csrf_protect
@require_POST
def restaurant_confirm_pickup(request, order_id):
    restaurant, error = _restaurant_for_request(request)
    if error:
        return error
    order = get_object_or_404(Order, id=order_id, restaurant=restaurant)
    if order.order_type != Order.OrderType.PICKUP:
        return _error("Only pickup orders are confirmed by the restaurant.")
    if order.status != Order.Status.READY_FOR_PICKUP:
        return _error("Order must be ready before pickup can be confirmed.", 409)
    try:
        code = str(_json_body(request).get("confirmationCode", "")).strip()
    except ValueError as body_error:
        return _error(str(body_error))
    if len(code) != 4 or not code.isascii() or not code.isdigit():
        return _error("Enter the customer's 4-digit confirmation code.")
    return _confirm_order_with_code(
        order, code, "Pickup", {Order.Status.READY_FOR_PICKUP}
    )


def _delivery_partner_profile(request):
    role_error = _require_role(request, AccountProfile.Role.DELIVERY_PARTNER)
    if role_error:
        return None, role_error
    return _account_profile(request), None


@require_GET
def delivery_profile(request):
    profile, error = _delivery_partner_profile(request)
    if error:
        return error
    return JsonResponse(
        {
            "name": request.user.get_full_name() or request.user.email,
            "email": request.user.email,
            "phone": profile.phone,
            "approved": profile.approved,
            "location": _latest_delivery_location(profile),
            "dispatchRadiusKm": settings.DELIVERY_DISPATCH_RADIUS_KM,
        }
    )


@csrf_protect
@require_http_methods(["GET", "POST", "DELETE"])
def delivery_location(request):
    profile, error = _delivery_partner_profile(request)
    if error:
        return error
    if request.method == "GET":
        location = _latest_delivery_location(profile)
        return JsonResponse({"location": location, "sharing": location is not None})
    if request.method == "DELETE":
        profile.latitude = None
        profile.longitude = None
        profile.location_updated_at = None
        profile.save(update_fields=["latitude", "longitude", "location_updated_at"])
        return JsonResponse(
            {
                "message": "Location sharing stopped.",
                "sharing": False,
                "dispatchRadiusKm": settings.DELIVERY_DISPATCH_RADIUS_KM,
            }
        )
    try:
        latitude, longitude = _coordinates_from_data(_json_body(request))
    except ValueError as coordinate_error:
        return _error(str(coordinate_error))
    if latitude is None:
        return _error("Provide your current latitude and longitude.")
    profile.latitude = latitude
    profile.longitude = longitude
    profile.location_updated_at = timezone.now()
    profile.save(update_fields=["latitude", "longitude", "location_updated_at"])
    return JsonResponse(
        {
            "message": "Location updated.",
            "location": _latest_delivery_location(profile),
            "sharing": True,
            "dispatchRadiusKm": settings.DELIVERY_DISPATCH_RADIUS_KM,
        }
    )


@require_GET
def delivery_dashboard(request):
    profile, error = _delivery_partner_profile(request)
    if error:
        return error
    if request.GET.get("live") == "1":
        data = {"current": _delivery_active(profile), "available": _delivery_offers(profile)}
        if request.GET.get("summary") == "1":
            data["summary"] = _delivery_summary(profile)
        return JsonResponse(data)
    return JsonResponse(_delivery_summary(profile))


def _delivery_summary(profile):
    orders = Order.objects.filter(delivery_partner=profile)
    start, end = _day_bounds(timezone.localdate())
    counts = orders.filter(status=Order.Status.COMPLETED).aggregate(
        total=Count("pk"), today=Count("pk", filter=Q(created_at__gte=start, created_at__lt=end)),
    )
    recent_completed = (
        orders.filter(status=Order.Status.COMPLETED)
        .select_related("restaurant", "delivery_partner")
        .prefetch_related("items")
        .order_by("-created_at")[:20]
    )
    return (
        {
            "todayDeliveries": counts["today"],
            "completedDeliveries": counts["total"],
            "earningsTracked": False,
            "recentCompleted": [
                _delivery_order_data(order) for order in recent_completed
            ],
        }
    )


def _delivery_order_data(order):
    return {
        "id": str(order.id),
        "orderNumber": _order_public_number(order),
        "dailyOrderNumber": order.daily_order_number,
        "date": timezone.localtime(order.created_at).strftime("%d %b %Y, %I:%M %p"),
        "statusCode": order.status,
        "status": order.get_status_display(),
        "orderType": order.order_type,
        "restaurantPayout": float(order.restaurant_payout),
        "collectAmount": float(order.customer_total - (order.gateway_amount if order.gateway_payment_status == "success" else 0)),
        **_delivery_option_snapshot_data(order),
        "restaurant": {
            "name": order.restaurant.name,
            "address": order.restaurant.address,
            "latitude": (
                float(order.restaurant.latitude)
                if order.restaurant.latitude is not None
                else None
            ),
            "longitude": (
                float(order.restaurant.longitude)
                if order.restaurant.longitude is not None
                else None
            ),
        },
        "customer": {
            "name": order.customer_name,
            "phone": order.customer_phone,
            "address": order.delivery_address,
            "latitude": (
                float(order.delivery_latitude)
                if order.delivery_latitude is not None
                else None
            ),
            "longitude": (
                float(order.delivery_longitude)
                if order.delivery_longitude is not None
                else None
            ),
        },
        "items": [
            {
                "name": item.food_name,
                "quantity": item.quantity,
                "total": float(item.line_total),
                "variantId": item.variant_id,
                "addons": item.addons,
            }
            for item in (order.items.all() if order.delivery_partner_id else ())
        ],
        "location": (
            _latest_delivery_location(order.delivery_partner)
            if order.delivery_partner_id
            else None
        ),
    }


@require_GET
def delivery_available_orders(request):
    profile, error = _delivery_partner_profile(request)
    if error:
        return error
    return JsonResponse(_delivery_offers(profile))


def _delivery_offers(profile):
    orders = Order.objects.filter(
        order_type=Order.OrderType.DELIVERY,
        status=Order.Status.READY_FOR_PICKUP,
        delivery_partner__isnull=True,
    ).select_related("restaurant")
    driver_location = _latest_delivery_location(profile)
    fresh_partner_locations = (
        AccountProfile.objects.filter(
            role=AccountProfile.Role.DELIVERY_PARTNER,
            approved=True,
            latitude__isnull=False,
            longitude__isnull=False,
            location_updated_at__gte=timezone.now() - LIVE_LOCATION_MAX_AGE,
        ).values_list("latitude", "longitude")
    )
    offers = []
    eligible_count = 0
    nearby_counts = {}
    radius_km = settings.DELIVERY_DISPATCH_RADIUS_KM
    for order in orders:
        distance = None
        if (
            driver_location
            and order.restaurant.latitude is not None
            and order.restaurant.longitude is not None
        ):
            distance = _distance_km(
                driver_location["latitude"],
                driver_location["longitude"],
                order.restaurant.latitude,
                order.restaurant.longitude,
            )
        eligible = distance is not None and distance <= radius_km
        eligible_count += int(eligible)
        if (order.restaurant_id not in nearby_counts and order.restaurant.latitude is not None
                and order.restaurant.longitude is not None):
            nearby_counts[order.restaurant_id] = sum(
                1
                for partner_latitude, partner_longitude in fresh_partner_locations
                if _distance_km(
                    partner_latitude,
                    partner_longitude,
                    order.restaurant.latitude,
                    order.restaurant.longitude,
                ) <= radius_km
            )
        nearby_partner_count = nearby_counts.get(order.restaurant_id, 0)
        offer = _delivery_order_data(order)
        if not order.delivery_partner_id:
            offer["customer"] = {
                "name": "Customer",
                "phone": "",
                "address": "Details available after assignment",
                "latitude": None,
                "longitude": None,
            }
            offer["items"] = []
        if eligible:
            eligibility_message = "Within dispatch range"
        elif not driver_location:
            eligibility_message = "Share location to see which offers are within dispatch range"
        elif order.restaurant.latitude is None or order.restaurant.longitude is None:
            eligibility_message = "Restaurant map location missing; offer remains open"
        elif nearby_partner_count:
            eligibility_message = "Open offer; a nearby partner can accept"
        else:
            eligibility_message = "Open offer; waiting for a partner within dispatch range"
        offer.update(
            {
                "eligible": eligible,
                "distanceKm": round(distance, 2) if distance is not None else None,
                "dispatchRadiusKm": radius_km,
                "nearbyPartnerCount": nearby_partner_count,
                "eligibilityMessage": eligibility_message,
            }
        )
        offers.append(offer)
    return (
        {
            "orders": offers,
            "eligibleCount": eligible_count,
            "dispatchRadiusKm": radius_km,
            "locationRequired": driver_location is None,
        }
    )


@require_GET
def delivery_current_order(request):
    profile, error = _delivery_partner_profile(request)
    if error:
        return error
    return JsonResponse(_delivery_active(profile))


def _delivery_active(profile):
    orders = list(
        Order.objects.filter(
            delivery_partner=profile,
            status__in=[
                Order.Status.ASSIGNED,
                Order.Status.PICKED_UP,
                Order.Status.OUT_FOR_DELIVERY,
            ],
        )
        .select_related("restaurant", "delivery_partner")
        .prefetch_related("items")
        .order_by("-created_at")
    )
    delivery_orders = [_delivery_order_data(order) for order in orders]
    return (
        {
            "orders": delivery_orders,
            "order": delivery_orders[0] if delivery_orders else None,
        }
    )


@csrf_protect
@require_http_methods(["PUT", "POST"])
def delivery_accept_order(request, order_id):
    profile, error = _delivery_partner_profile(request)
    if error:
        return error
    with transaction.atomic():
        profile = AccountProfile.objects.select_for_update().get(pk=profile.pk)
        order = get_object_or_404(Order.objects.select_for_update(), id=order_id)
        if order.order_type != Order.OrderType.DELIVERY:
            return _error("Pickup orders do not need a delivery partner.", 400)
        if (
            order.status != Order.Status.READY_FOR_PICKUP
            or order.delivery_partner_id is not None
        ):
            return _error("This delivery is no longer available.", 409)
        driver_location = _latest_delivery_location(profile)
        if driver_location is None:
            return _error("Share your current location before accepting deliveries.", 409)
        if order.restaurant.latitude is None or order.restaurant.longitude is None:
            return _error(
                "This restaurant has no saved map location yet. The order remains open.",
                409,
            )
        distance = _distance_km(
            driver_location["latitude"],
            driver_location["longitude"],
            order.restaurant.latitude,
            order.restaurant.longitude,
        )
        if distance > settings.DELIVERY_DISPATCH_RADIUS_KM:
            return _error(
                "This order is outside your dispatch range and remains open for a nearby partner.",
                409,
            )
        order.delivery_partner = profile
        order.status = Order.Status.ASSIGNED
        order.save(update_fields=["delivery_partner", "status"])
    return JsonResponse(
        {"message": "Delivery assigned to you.", "order": _delivery_order_data(order)}
    )


@csrf_protect
@require_http_methods(["PUT", "POST"])
@transaction.atomic
def delivery_update_status(request, order_id):
    profile, error = _delivery_partner_profile(request)
    if error:
        return error
    order = get_object_or_404(Order.objects.select_for_update(), id=order_id, delivery_partner=profile)
    try:
        requested_status = str(_json_body(request).get("status", "")).upper()
    except ValueError as body_error:
        return _error(str(body_error))
    if requested_status == "PICKED_UP" and order.status == Order.Status.ASSIGNED:
        order.status = Order.Status.PICKED_UP
    elif requested_status == "ON_THE_WAY" and order.status == Order.Status.PICKED_UP:
        order.status = Order.Status.OUT_FOR_DELIVERY
    else:
        return _error("Invalid delivery status transition.", 409)
    order.save(update_fields=["status"])
    return JsonResponse({"message": "Delivery status updated.", "status": order.status})


@csrf_protect
@require_http_methods(["POST", "DELETE"])
def delivery_update_location(request, order_id):
    profile, error = _delivery_partner_profile(request)
    if error:
        return error
    order = get_object_or_404(
        Order,
        id=order_id,
        delivery_partner=profile,
        status__in=[Order.Status.PICKED_UP, Order.Status.OUT_FOR_DELIVERY],
    )
    if request.method == "DELETE":
        profile.latitude = None
        profile.longitude = None
        profile.location_updated_at = None
        profile.save(update_fields=["latitude", "longitude", "location_updated_at"])
        return JsonResponse({"message": "Location sharing stopped."})
    try:
        data = _json_body(request)
        latitude = Decimal(str(data.get("latitude")))
        longitude = Decimal(str(data.get("longitude")))
    except (ValueError, InvalidOperation, TypeError):
        return _error("Provide valid latitude and longitude coordinates.")
    if not latitude.is_finite() or not longitude.is_finite() or not (-90 <= latitude <= 90) or not (-180 <= longitude <= 180):
        return _error("Coordinates are outside valid ranges.")
    profile.latitude = latitude.quantize(Decimal("0.000001"))
    profile.longitude = longitude.quantize(Decimal("0.000001"))
    profile.location_updated_at = timezone.now()
    profile.save(update_fields=["latitude", "longitude", "location_updated_at"])
    from .order_events import publish_refresh
    transaction.on_commit(lambda: publish_refresh(order.pk), robust=True)
    return JsonResponse({"message": "Location updated.", "updatedAt": profile.location_updated_at.isoformat()})


@csrf_protect
@require_http_methods(["PUT", "POST"])
def delivery_complete_order(request, order_id):
    profile, error = _delivery_partner_profile(request)
    if error:
        return error
    order = get_object_or_404(Order, id=order_id, delivery_partner=profile)
    if order.status not in {Order.Status.PICKED_UP, Order.Status.OUT_FOR_DELIVERY}:
        return _error("Pick up the order before confirming delivery.", 409)
    try:
        code = str(_json_body(request).get("confirmationCode", "")).strip()
    except ValueError as body_error:
        return _error(str(body_error))
    if len(code) != 4 or not code.isascii() or not code.isdigit():
        return _error("Enter the customer's 4-digit confirmation code.")
    return _confirm_order_with_code(
        order,
        code,
        "Delivery",
        {Order.Status.PICKED_UP, Order.Status.OUT_FOR_DELIVERY},
    )


def _confirm_order_with_code(order, code, completion_label, allowed_statuses):
    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(id=order.id)
        if (locked_order.delivery_partner_id != order.delivery_partner_id
                or locked_order.restaurant_id != order.restaurant_id
                or locked_order.order_type != order.order_type):
            return _error("Order assignment changed. Reload the order.", 409)
        if locked_order.status not in allowed_statuses:
            return _error("Order is not ready for confirmation.", 409)
        if locked_order.confirmation_attempts >= 5:
            return _error("Too many incorrect codes. Ask the customer to contact support.", 429)
        if not locked_order.confirmation_code or not secrets.compare_digest(
            code, locked_order.confirmation_code
        ):
            Order.objects.filter(id=locked_order.id).update(
                confirmation_attempts=F("confirmation_attempts") + 1
            )
            return _error("Confirmation code is incorrect.", 400)
        from .rewards import complete_order
        locked_order.status = Order.Status.COMPLETED
        locked_order.save(update_fields=["status"])
        try:
            with transaction.atomic():
                complete_order(locked_order)
        except Exception:
            # Failed bonus work must not roll back an OTP-confirmed delivery.
            logger.exception("Referral credit needs review for order %s", locked_order.pk)
            from .models import WebsiteEvent
            transaction.on_commit(lambda: WebsiteEvent.objects.create(
                feature="rewards", reason=f"Review referral credit for order {locked_order.pk}"), robust=True)
        if locked_order.delivery_partner_id and not Order.objects.filter(
            delivery_partner_id=locked_order.delivery_partner_id,
            status__in=[Order.Status.ASSIGNED, Order.Status.PICKED_UP, Order.Status.OUT_FOR_DELIVERY],
        ).exists():
            AccountProfile.objects.filter(pk=locked_order.delivery_partner_id).update(
                latitude=None, longitude=None, location_updated_at=None
            )
    return JsonResponse(
        {
            "message": f"{completion_label} confirmed.",
            "status": Order.Status.COMPLETED,
        }
    )


def _order_timeline(status, order_type="delivery"):
    cancelled = status == Order.Status.CANCELLED
    placed = status in {
        Order.Status.PAID,
        Order.Status.PLACED,
        Order.Status.ACCEPTED,
        Order.Status.PREPARING,
        Order.Status.READY_FOR_PICKUP,
        Order.Status.ASSIGNED,
        Order.Status.PICKED_UP,
        Order.Status.OUT_FOR_DELIVERY,
        Order.Status.COMPLETED,
    }
    preparing_done = status in {
        Order.Status.READY_FOR_PICKUP,
        Order.Status.ASSIGNED,
        Order.Status.PICKED_UP,
        Order.Status.OUT_FOR_DELIVERY,
        Order.Status.COMPLETED,
    }
    out_for_delivery = status in {
        Order.Status.ASSIGNED,
        Order.Status.PICKED_UP,
        Order.Status.OUT_FOR_DELIVERY,
    }
    delivered = status == Order.Status.COMPLETED
    pickup = order_type == "pickup"
    return [
        {
            "status": (
                "Order cancelled"
                if cancelled
                else ("Payment failed" if status == Order.Status.PAYMENT_FAILED else ("Order placed" if placed else "Payment pending"))
            ),
            "completed": placed or cancelled,
            "active": status in {Order.Status.PAYMENT_PENDING, Order.Status.PLACED},
        },
        {
            "status": "Preparing",
            "completed": preparing_done,
            "active": status in {Order.Status.ACCEPTED, Order.Status.PREPARING},
        },
        {
            "status": "Ready for pickup" if pickup else "On the way",
            "completed": delivered,
            "active": status == Order.Status.READY_FOR_PICKUP if pickup else out_for_delivery,
        },
        {
            "status": "Collected" if pickup else "Delivered",
            "completed": delivered,
            "active": False,
        },
    ]


@require_GET
def current_order(request):
    role_error = _require_role(request, AccountProfile.Role.CUSTOMER)
    if role_error:
        return role_error
    order = Order.objects.filter(customer=request.user).first()
    if order is None:
        return _error("No current order.", 404)
    return order_detail(request, order.id)


@require_GET
def reorder_preview(request, order_id):
    """Prepare a fresh cart without reserving stock or creating an order."""
    role_error = _require_role(request, AccountProfile.Role.CUSTOMER)
    if role_error:
        return role_error
    order = get_object_or_404(Order, pk=order_id, customer=request.user)
    if order.status != Order.Status.COMPLETED:
        return _error("Only completed orders can be repeated.", 409)

    previous = list(order.items.order_by("pk"))
    try:
        submitted = [{
            "foodId": line.food_id, "quantity": line.quantity,
            "variantId": line.variant_id,
            "addonIds": [addon["id"] for addon in line.addons],
        } for line in previous]
        current = _order_items({"items": submitted})
    except ValidationError as error:
        return _error(" ".join(error.messages), 409)
    except (KeyError, TypeError, ValueError):
        return _error("This menu has changed. Please choose items from the menu.", 409)

    cart = []
    changed = False
    for old, (food, quantity, variant, variant_id, addons, price) in zip(previous, current):
        display_name = (f"{food.name} ({variant})" if variant else food.name)[:160]
        if (food.restaurant_id != order.restaurant_id or display_name != old.food_name
                or variant != old.variant_name
                or [a["name"] for a in addons] != [a.get("name") for a in old.addons]):
            return _error(f"{old.food_name} has changed. Please choose it from the menu.", 409)
        changed |= price != old.unit_price
        ids = [a["id"] for a in addons]
        cart.append({
            "foodId": food.pk, "name": food.name, "description": food.description,
            "image": _food_image_url(food, request),
            "restaurantId": food.restaurant_id, "restaurantName": food.restaurant.name,
            "quantity": float(quantity), "quantityUnit": food.quantity_unit,
            "price": float(price), "variantId": variant_id, "variantName": variant,
            "addons": addons, "addonIds": ids,
        })
    response = JsonResponse({"items": cart, "priceChanged": changed})
    response["Cache-Control"] = "private, no-store"
    return response


@require_GET
def customer_order_history(request):
    role_error = _require_role(request, AccountProfile.Role.CUSTOMER)
    if role_error:
        return role_error
    orders = (
        Order.objects.filter(customer=request.user)
        .select_related("restaurant")
        .prefetch_related("items")
        .order_by("-created_at")
    )
    if "page" in request.GET:
        past = Q(status__in=[Order.Status.COMPLETED, Order.Status.CANCELLED, Order.Status.PAYMENT_FAILED])
        if request.GET.get("group") == "past":
            orders = orders.filter(past)
        elif request.GET.get("group") == "active":
            orders = orders.exclude(past)
        orders = orders.order_by("-created_at", "-pk")
    orders, meta = _page(request, orders, 10)
    return JsonResponse(
        {
            **meta,
            "orders": [
                {
                    "id": str(order.id),
                    "orderNumber": _order_public_number(order),
                    "dailyOrderNumber": order.daily_order_number,
                    "createdAt": timezone.localtime(order.created_at).strftime(
                        "%d %b %Y, %I:%M %p"
                    ),
                    "status": order.get_status_display(),
                    "restaurantName": order.restaurant.name,
                    "orderType": order.get_order_type_display(),
                    **_delivery_option_snapshot_data(order),
                    "total": float(order.customer_total),
                    "items": [
                        {
                            "name": item.food_name,
                            "quantity": item.quantity,
                            "variantId": item.variant_id,
                            "addons": item.addons,
                        }
                        for item in order.items.all()
                    ],
                }
                for order in orders
            ]
        }
    )


@csrf_protect
@require_http_methods(["POST", "PUT"])
def cancel_order(request, order_id):
    role_error = _require_role(request, AccountProfile.Role.CUSTOMER)
    if role_error:
        return role_error
    order = get_object_or_404(Order, id=order_id, customer=request.user)
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        if order.status != Order.Status.PLACED:
            return _error("Only new orders can be cancelled here.", 409)
        order.status = Order.Status.CANCELLED
        if order.gateway_payment_status == "success":
            order.refund_status = "pending"
        order.save(update_fields=["status", "refund_status"])
        _restore_order_stock(order)
    _request_order_refund(order)
    order.refresh_from_db()
    return JsonResponse({
        "message": "Order cancelled.",
        "status": order.status,
        "refundStatus": order.refund_status,
    })


def website_state(request):
    """Read once per request. Manual pauses always override automatic recovery."""
    import os
    from .models import WebsiteControl
    if hasattr(request, "_website_state"):
        return request._website_state
    row = WebsiteControl.objects.filter(pk=1).first() or WebsiteControl()
    now = timezone.now().timestamp()
    mode = row.mode
    disabled = {key for key in ("ads", "rewards", "daily", "payment", "whatsapp")
                if getattr(row, "pause_" + key)}
    if mode == "auto":
        tripped = {k for k, value in row.health.items() if value.get("until", 0) > now}
        disabled.update(tripped)
        try:
            # Five-minute average, normalized to the CPUs available to the process.
            busy = os.getloadavg()[1] >= 1.5 * len(os.sched_getaffinity(0))
        except (AttributeError, OSError):
            busy = False
        mode = "emergency" if len(tripped) >= 3 else "lite" if busy else "normal"
    if mode in ("lite", "emergency"):
        disabled.update(("ads", "rewards"))
    if mode == "emergency":
        disabled.update(("payment", "daily"))
    if "payment" in disabled:
        disabled.add("daily")
    request._website_control = row
    request._website_state = {"siteMode": mode, "pausedFeatures": sorted(disabled)}
    return request._website_state


def feature_result(request, feature, failed):
    """Three server failures in two minutes pause the feature for two minutes.
    After cooldown a real request can retry. Three successes clear the incident.
    """
    from .models import WebsiteControl, WebsiteEvent
    policy = request._website_control
    if policy.mode != "auto" or (not failed and feature not in policy.health):
        return
    try:
        with transaction.atomic():
            row = WebsiteControl.objects.select_for_update().filter(pk=1, mode="auto").first()
            if not row:
                return
            now = timezone.now().timestamp()
            state = row.health.get(feature, {})
            if state.get("until", 0) > now:
                return
            if failed:
                count = state.get("count", 0) + 1 if now - state.get("start", 0) < 120 else 1
                if count >= 3 or state.get("until"):
                    row.health[feature] = {"until": now + 120}
                    WebsiteEvent.objects.create(feature=feature, reason="Server errors. Paused for 120 seconds.")
                else:
                    row.health[feature] = {"count": count, "start": now if count == 1 else state["start"]}
            elif state.get("until"):
                state["success"] = state.get("success", 0) + 1
                if state["success"] >= 3:
                    row.health.pop(feature)
                    WebsiteEvent.objects.create(feature=feature, reason="Recovered after three successful requests.")
            elif state:
                row.health.pop(feature)
            else:
                return
            row.save(update_fields=["health"])
    except Exception:
        logger.exception("Could not record website health for %s", feature)


def controlled_request(request, handler, *args, **kwargs):
    """Never intercept payment callbacks, order status, refunds or existing subscriptions."""
    from .turnstile import check_request
    rejection = check_request(request)
    if rejection is not None:
        return rejection
    route = request.path.rstrip("/")
    feature = {"/api/customer/ad": "ads", "/api/customer/rewards": "rewards",
               "/api/auth/whatsapp/send": "whatsapp", "/api/customer/orders": "payment"}.get(route)
    if route in ("/api/customer/daily", "/api/restaurant/ads", "/api/advertiser/panel") and request.method == "POST":
        if request.content_type == "multipart/form-data" and route == "/api/advertiser/panel":
            return handler(request, *args, **kwargs)
        try:
            action = _json_body(request).get("action")
        except ValueError:
            action = None
        if route.endswith("/daily") and action in ("subscribe", "pay"):
            feature = "daily"
        elif not route.endswith("/daily") and action in ("create", "pay", "resume"):
            disabled = website_state(request)["pausedFeatures"]
            if "ads" in disabled or (action == "pay" and "payment" in disabled):
                return _error("New promotions are temporarily paused.", 503)
    if not feature:
        return handler(request, *args, **kwargs)
    paused = website_state(request)["pausedFeatures"]
    if feature in paused:
        if feature == "ads":
            return JsonResponse({"ads": [], "ad": None, "counted": False})
        if feature == "payment":
            return handler(request, *args, **kwargs)
        return _error("This feature is temporarily paused. Try again later.", 409)
    try:
        response = handler(request, *args, **kwargs)
    except Exception:
        if feature != "payment":
            feature_result(request, feature, True)
        raise
    if feature == "payment":
        if response.status_code == 502 or (response.status_code == 201 and settings.CASHFREE_ENABLED):
            feature_result(request, feature, response.status_code == 502)
    elif response.status_code >= 500 or response.status_code < 300:
        feature_result(request, feature, response.status_code >= 500)
    return response
