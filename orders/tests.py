import base64
import hashlib
import hmac
import json
import os
import random
import struct
import tempfile
import zlib
from unittest.mock import Mock, patch
from io import BytesIO, StringIO
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.core.management import call_command
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import Http404, JsonResponse
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from .models import (
    AccountProfile,
    Category,
    DeliverySpeedOption,
    Food,
    FoodImage,
    Order,
    OrderItem,
    PricingSettings,
    Restaurant,
)
from ramjicart.urls import uploaded_media


class DeliveryCartAPITests(TestCase):
    @override_settings(CASHFREE_ENABLED=True)
    @override_settings(CACHES={"default":{"BACKEND":"django.core.cache.backends.locmem.LocMemCache", "LOCATION":"cod-mode-tests"}})
    def test_emergency_cod_and_safe_retry(self):
        from .models import WebsiteControl
        import uuid
        self.login_customer()
        WebsiteControl.objects.update_or_create(pk=1, defaults={"mode":"emergency"})
        config = self.client.get("/api/config/public").json()
        self.assertFalse(config["cashfreeEnabled"])
        self.assertIn("daily", config["pausedFeatures"])
        payload = self.order_payload(checkoutKey=str(uuid.uuid4()), expectOnline=True)
        path = "/api/customer/orders"
        self.assertEqual(self.client.post(path, payload, format="json").status_code, 409)
        payload["expectOnline"] = False
        result = self.client.post(path, payload, format="json")
        self.assertEqual(result.status_code, 201, result.content)
        self.assertFalse(result.json()["paymentRequired"])
        order = Order.objects.get(pk=result.json()["orderId"])
        self.assertEqual(order.gateway_payment_status, "not_required")
        detail = self.client.get(path + "/" + str(order.pk)).json()
        self.assertEqual(detail["collectAmount"], float(order.customer_total))
        WebsiteControl.objects.filter(pk=1).update(mode="normal")
        replay = self.client.post(path, payload, format="json")
        self.assertEqual(replay.json()["orderId"], str(order.pk))
        self.assertEqual(Order.objects.filter(customer=self.customer).count(), 1)

    def test_lite_and_manual_pauses(self):
        from .models import WebsiteControl
        self.login_customer()
        WebsiteControl.objects.update_or_create(pk=1, defaults={"mode":"lite", "pause_daily":True})
        self.assertEqual(self.client.get("/api/customer/rewards").status_code, 409)
        self.assertEqual(self.client.post("/api/customer/ad", {}, format="json").json()["ads"], [])
        self.assertEqual(self.client.post("/api/customer/daily", {"action":"subscribe"}, format="json").status_code, 409)
        self.assertEqual(self.client.post("/api/customer/checkout/quote", self.order_payload(), format="json").status_code, 200)

    def test_owner_control_permissions(self):
        from .models import WebsiteControl
        from django.contrib import admin
        from types import SimpleNamespace
        panel = admin.site._registry[WebsiteControl]
        self.assertFalse(panel.has_change_permission(SimpleNamespace(user=self.customer)))
        self.assertTrue(panel.has_change_permission(SimpleNamespace(user=SimpleNamespace(is_superuser=True))))
        self.assertEqual(reverse("admin:orders_websitecontrol_change", args=[1]), "/admin/orders/websitecontrol/1/change/")

    def test_feature_recovery(self):
        from .models import WebsiteControl, WebsiteEvent
        from .views import website_state, feature_result
        from types import SimpleNamespace
        WebsiteControl.objects.update_or_create(pk=1, defaults={"mode":"auto"})
        for _ in range(3):
            request = SimpleNamespace()
            website_state(request)
            feature_result(request, "payment", True)
        self.assertIn("payment", website_state(SimpleNamespace())["pausedFeatures"])
        WebsiteControl.objects.filter(pk=1).update(health={"payment":{"until":1}})
        for _ in range(3):
            request = SimpleNamespace()
            self.assertNotIn("payment", website_state(request)["pausedFeatures"])
            feature_result(request, "payment", False)
        self.assertEqual(WebsiteControl.objects.get(pk=1).health, {})
        self.assertEqual(WebsiteEvent.objects.filter(feature="payment").count(), 2)

    def test_menu_queries_do_not_grow_per_product(self):
        import json
        from .views import foods, popular_foods

        self.restaurant.city = "Basti"
        self.restaurant.save(update_fields=["city"])
        Food.objects.bulk_create([
            Food(restaurant=self.restaurant, name=f"Item {i}", price=20, available=True)
            for i in range(12)
        ])
        request = RequestFactory().get("/", {"latitude":"26.80", "longitude":"82.73"})
        for view, expected in ((foods, 13), (popular_foods, 4)):
            # Nearby shops, category exclusions, menu and images.
            with self.subTest(view=view.__name__), self.assertNumQueries(4):
                response = view(request)
            self.assertEqual(len(json.loads(response.content)), expected)


    @override_settings(CASHFREE_ENABLED=False)
    def test_rewards_first_completed_order(self):
        from .models import RewardWallet, RewardSettings
        from .rewards import register_invite, complete_order
        self.login_customer()
        parent = RewardWallet.objects.create(user=get_user_model().objects.create_user(username="parent"))
        RewardSettings.objects.filter(pk=1).update(first_order_bonus=40)
        register_invite(self.customer, parent.code)
        created = self.client.post("/api/customer/orders", self.order_payload(), format="json")
        order = Order.objects.get(pk=created.json()["orderId"])
        order.status = Order.Status.COMPLETED
        order.save(update_fields=["status"])
        complete_order(order)
        complete_order(order)
        parent.refresh_from_db()
        self.assertEqual(parent.balance, 40)

    def test_rewards_claims(self):
        from .models import RewardWallet, DailyQuiz, RewardSettings
        from .rewards import register_invite
        url = "/api/customer/rewards"
        self.assertEqual(self.client.get(url).status_code,401)
        self.login_customer()
        parent = RewardWallet.objects.create(user=get_user_model().objects.create_user(username="inviter"))
        RewardSettings.objects.update_or_create(pk=1, defaults={"first_quiz_bonus":10,"welcome_bonus":2})
        register_invite(self.customer,parent.code)
        quiz = DailyQuiz.objects.create(question="Test?",option_a="1",option_b="2",option_c="3",correct="B")
        for body in [{"action":"check"},{"action":"quiz","answer":"B","quiz":quiz.pk}]:
            result = self.client.post(url,body,format="json")
            self.assertEqual(result.status_code,200,result.content)
            self.assertEqual(self.client.post(url,body,format="json").status_code,409)
        self.assertEqual(result.json()["balance"],12)
        parent.refresh_from_db()
        self.assertEqual(parent.balance,10)

    @override_settings(CASHFREE_ENABLED=False)
    def test_rewards_checkout(self):
        from .models import RewardWallet, Coupon
        from .rewards import release
        self.login_customer()
        wallet = RewardWallet.objects.create(user=self.customer,balance=100)
        coupon = Coupon.objects.create(private=True,code="FIRST")
        def buy(**extra):
            return self.client.post("/api/customer/orders",dict(self.order_payload(),**extra),format="json")
        self.assertEqual(buy(coupon="FIRST").status_code,400)
        coupon.customers.add(self.customer.account_profile)
        self.assertEqual(buy(coupon="FIRST").status_code,201)
        self.assertEqual(buy(coupon="FIRST").status_code,400)
        paid = buy(coinBlocks=1)
        self.assertEqual(paid.status_code,201,paid.content)
        order = Order.objects.get(pk=paid.json()["orderId"])
        self.assertEqual(order.customer_total,295)
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance,0)
        release(order)
        release(order)
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance,100)

    @override_settings(CASHFREE_ENABLED=False)
    def test_menu_to_pickup_and_delivery(self):
        def partner(role):
            user = get_user_model().objects.create_user(username=role, email=f"{role}@example.test")
            AccountProfile.objects.create(user=user, role=role, approved=True)
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")
            return user, client

        owner, shop = partner(AccountProfile.Role.RESTAURANT)
        _, driver = partner(AccountProfile.Role.DELIVERY_PARTNER)
        self.restaurant.owner = owner
        self.restaurant.latitude = Decimal("26.800000")
        self.restaurant.longitude = Decimal("82.730000")
        self.restaurant.save()
        self.login_customer()

        def call(client, method, url, payload=None, expected=200, fmt="json"):
            result = getattr(client, method)("/api/" + url, payload, format=fmt)
            self.assertEqual(result.status_code, expected, (url, result.content[:300]))
            return result.json()

        product = dict(productName="Paneer roll", productCategory=self.category.name,
                       productPrice="80.00", quantityUnit="piece", stockQuantity="4",
                       clientRequestId="menu-test-1", variants="Regular:80", addons="Dip:5")
        created = call(shop, "post", "restaurant/products", product, 201, "multipart")
        replay = call(shop, "post", "restaurant/products", product, 200, "multipart")
        self.assertEqual(replay["id"], created["id"])
        product_url = f"restaurant/products/{created['id']}"
        call(shop, "put", product_url, {"stockQuantity":"2.5"}, 400)
        call(shop, "put", product_url, {"quantityUnit":"kg"})
        toggled = call(shop, "put", product_url, {"available":False})
        self.assertEqual(toggled["quantityUnit"], "kg")
        call(shop, "put", product_url, {"quantityUnit":"piece", "available":True})
        food = Food.objects.get(pk=created["id"])
        call(driver, "post", "delivery/location", {"latitude":26.80, "longitude":82.73})
        for kind in ("pickup", "delivery"):
            payload = {"orderType":kind, "items":[{"foodId":food.pk, "quantity":1,
                "variantId":created["variants"][0]["id"], "addonIds":[created["addons"][0]["id"]]}]}
            if kind == "delivery":
                payload.update(deliveryAddress="Market Road", latitude="26.80", longitude="82.73", deliveryOption=DeliverySpeedOption.Code.FAST)
            else:
                payload.update(deliveryAddress="Previous address", latitude="26.80", longitude="82.73")
            quote = call(self.client, "post", "customer/checkout/quote", payload)
            self.assertEqual(quote["itemTotal"], 85)
            self.assertEqual(quote["deliveryFee"], 20 if kind == "delivery" else 0)
            result = call(self.client, "post", "customer/orders", payload, 201)
            self.assertEqual(result["quote"], quote)
            order_id = result["orderId"]
            if kind == "pickup":
                self.assertEqual(Order.objects.get(pk=order_id).delivery_address, "")
            revision = call(shop, "get", "restaurant/orders?revision=")["revision"]
            same = call(shop, "get", "restaurant/orders?revision=" + revision)
            self.assertTrue(same["unchanged"])
            self.assertNotIn("orders", same)
            tracking = call(self.client, "get", "customer/orders/" + order_id + "?tracking=1")
            self.assertNotIn("items", tracking)
            self.assertEqual(tracking["id"], order_id)
            path = "restaurant/orders/" + order_id
            trip = "delivery/orders/" + order_id
            code = {"confirmationCode":result["confirmationCode"]}
            for status in ("confirmed", "preparing", "ready"):
                call(shop, "put", path, {"status":status})
            changed = call(shop, "get", "restaurant/orders?revision=" + revision)
            self.assertNotEqual(revision, changed["revision"])
            self.assertTrue(changed["orders"])
            offers = call(driver, "get", "delivery/orders/available")["orders"]
            live = call(driver, "get", "delivery/dashboard?live=1&summary=1")
            self.assertEqual(live["available"]["orders"], offers)
            self.assertEqual(live["summary"], call(driver, "get", "delivery/dashboard"))
            self.assertNotIn("summary", call(driver, "get", "delivery/dashboard?live=1"))
            call(self.client, "get", "delivery/dashboard?live=1", expected=403)
            self.assertEqual([o["id"] for o in offers], [order_id] if kind == "delivery" else [])
            if kind == "pickup":
                call(driver, "put", trip + "/accept", {}, 400)
                call(shop, "post", path + "/confirm-pickup", code)
            else:
                call(shop, "post", path + "/confirm-pickup", code, 400)
                call(driver, "put", trip + "/accept", {})
                live = call(driver, "get", "delivery/dashboard?live=1")
                self.assertEqual(live["current"]["orders"][0]["id"], order_id)
                self.assertEqual(live["available"]["orders"], [])
                for status in ("PICKED_UP", "ON_THE_WAY"):
                    call(driver, "put", trip + "/status", {"status":status})
                call(driver, "post", trip + "/complete", code)
            self.assertEqual(Order.objects.get(pk=order_id).status, Order.Status.COMPLETED)
            detail = call(self.client, "get", "customer/orders/" + order_id)
            self.assertEqual(detail["timeline"][-1]["status"], "Collected" if kind == "pickup" else "Delivered")
            self.assertTrue(call(shop, "get", "restaurant/orders")["orders"][0]["isToday"])
        food.refresh_from_db()
        self.assertEqual(food.stock_quantity, 2)

    def setUp(self):
        # DRF throttle counters live outside the test database.
        from django.core.cache import cache
        cache.delete("throttle_login_127.0.0.1")
        user_model = get_user_model()
        self.customer = user_model.objects.create_user(
            username="customer@example.test",
            email="customer@example.test",
            first_name="Test Customer",
            password="SafePassword!2026",
        )
        AccountProfile.objects.create(
            user=self.customer,
            role=AccountProfile.Role.CUSTOMER,
            phone="9000000000",
        )
        self.restaurant = Restaurant.objects.create(
            name="Test Kitchen",
            latitude=26.80, longitude=82.73,
            email="restaurant@example.test",
            approved=True,
            accepting_orders=True,
            commission_percentage=Decimal("5.00"),
            max_commission_percentage=Decimal("10.00"),
        )
        self.category = Category.objects.create(name="Meals")
        self.food = Food.objects.create(
            restaurant=self.restaurant,
            category=self.category,
            name="Test meal",
            price=Decimal("100.00"),
            stock_quantity=Decimal("5"),
            variants=[
                {"id": "large", "name": "Large", "price": "120.00"},
            ],
            addons=[
                {"id": "cheese", "name": "Extra cheese", "price": "15.00"},
            ],
            image="https://images.example.test/meal.png",
        )
        PricingSettings.objects.create(
            delivery_fee=Decimal("20.00"),
            delivery_platform_fee=Decimal("10.00"),
            pickup_platform_fee=Decimal("10.00"),
            minimum_commission=Decimal("1.00"),
        )
        DeliverySpeedOption.objects.update_or_create(
            code=DeliverySpeedOption.Code.FAST,
            defaults={
                "price": Decimal("20.00"),
                "time_text": "30-45 minutes",
                "is_enabled": True,
            },
        )
        DeliverySpeedOption.objects.update_or_create(
            code=DeliverySpeedOption.Code.SLOW,
            defaults={
                "price": Decimal("10.00"),
                "time_text": "45-60 minutes",
                "is_enabled": True,
                "free_above_amount": Decimal("240.00"),
            },
        )
        DeliverySpeedOption.objects.update_or_create(
            code=DeliverySpeedOption.Code.FREE_SLOT,
            defaults={
                "price": Decimal("0.00"),
                "time_text": "2pm-4pm",
                "is_enabled": True,
            },
        )
        self.client = APIClient()

    def login_customer(self):
        response = self.client.post(
            "/api/auth/login",
            {"email": self.customer.email, "password": "SafePassword!2026"},
            format="json",
        )
        body = response.json()
        self.assertEqual(response.status_code, 200, body)
        self.assertIn("accessToken", body)
        self.assertIn("refreshToken", body)
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {body['accessToken']}"
        )
        return body

    def order_payload(self, **overrides):
        payload = {
            "orderType": "delivery",
            "deliveryOption": DeliverySpeedOption.Code.FAST,
            "deliveryAddress": "12 Main Road, Delhi", "latitude":"26.80", "longitude":"82.73",
            "items": [
                {
                    "foodId": self.food.id,
                    "variantId": "large",
                    "addonIds": ["cheese"],
                    "quantity": 2,
                    "price": 0.01,
                }
            ],
        }
        payload.update(overrides)
        return payload

    @override_settings(CASHFREE_ENABLED=False, CACHES={"default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "partner-fee-tests"
    }})
    def test_partner_pricing_and_modes(self):
        self.login_customer()
        shop = self.restaurant
        shop.pickup_commission_percent = Decimal("0")
        shop.delivery_commission_percent = Decimal("8")
        shop.pickup_processing_fee = Decimal("0")
        shop.delivery_processing_fee = Decimal("3.50")
        shop.save()
        def quote(**changes):
            return self.client.post("/api/customer/checkout/quote", self.order_payload(**changes), format="json").json()
        pickup = quote(orderType="pickup")
        self.assertEqual((pickup["commissionAmount"], pickup["customerTotal"]), (0, 270))
        delivery = quote()
        self.assertEqual((delivery["commissionAmount"], delivery["customerTotal"]), (21.6, 293.5))
        stale = self.order_payload(customerTotal=300, gatewayAmount=43.5)
        self.assertEqual(self.client.post("/api/customer/orders", stale, format="json").status_code, 409)
        for mode, blocked in (("pickup", "delivery"), ("delivery", "pickup")):
            shop.order_mode = mode
            shop.save()
            preview = quote(orderType=blocked, deliveryOption="", autoSelectMode=True)
            self.assertEqual(preview["orderType"], mode)
            self.assertEqual(bool(preview["deliveryOptions"]), mode == "delivery")
            denied = self.client.post("/api/customer/orders", self.order_payload(
                orderType=blocked, autoSelectMode=True), format="json")
            self.assertEqual(denied.status_code, 400)
        created = self.client.post("/api/customer/orders", self.order_payload(), format="json")
        self.assertEqual(created.status_code, 201, created.json())
        order = Order.objects.get(pk=created.json()["orderId"])
        self.assertEqual(order.platform_fee, Decimal("3.50"))
        self.assertEqual(order.commission_percentage, Decimal("8"))
        self.assertEqual(order.restaurant_payout, Decimal("248.40"))
        with self.settings(CASHFREE_ENABLED=True):
            shop.order_mode = "pickup"
            shop.save()
            waived = self.client.post("/api/customer/orders", self.order_payload(
                orderType="pickup", customerTotal=270, gatewayAmount=0), format="json")
            self.assertEqual(waived.status_code, 201, waived.json())
            self.assertFalse(waived.json()["paymentRequired"])
        shop.delivery_commission_percent = Decimal("11")
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            shop.clean()

    def test_repeat_order_uses_current_menu_without_reserving_stock(self):
        self.login_customer()
        result = self.client.post("/api/customer/orders", self.order_payload(), format="json")
        order = Order.objects.get(pk=result.json()["orderId"])
        path = f"/api/customer/orders/{order.pk}/reorder"
        self.assertEqual(self.client.get(path).status_code, 409)
        Order.objects.filter(pk=order.pk).update(status=Order.Status.COMPLETED)
        self.food.variants[0]["price"] = "125.00"
        self.food.save(update_fields=["variants"])
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertTrue(data["priceChanged"])
        item = data["items"][0]
        self.assertEqual((item["quantity"], item["price"]), (2, 140))
        self.assertEqual((item["variantId"], item["addonIds"]), ("large", ["cheese"]))
        self.food.refresh_from_db()
        self.assertEqual(self.food.stock_quantity, 3)
        self.assertEqual(Order.objects.count(), 1)
        Food.objects.filter(pk=self.food.pk).update(stock_quantity=1)
        self.assertEqual(self.client.get(path).status_code, 409)
        Food.objects.filter(pk=self.food.pk).update(stock_quantity=3, addons=[])
        self.assertEqual(self.client.get(path).status_code, 409)

    def test_repeat_weighted_order_and_unavailable_product(self):
        self.login_customer()
        Food.objects.filter(pk=self.food.pk).update(quantity_unit="kg", variants=[])
        payload = self.order_payload(items=[{"foodId": self.food.pk, "quantity": "0.50"}])
        result = self.client.post("/api/customer/orders", payload, format="json")
        order = Order.objects.get(pk=result.json()["orderId"])
        Order.objects.filter(pk=order.pk).update(status=Order.Status.COMPLETED)
        path = f"/api/customer/orders/{order.pk}/reorder"
        line = self.client.get(path).json()["items"][0]
        self.assertEqual((line["quantityUnit"], line["quantity"]), ("kg", 0.5))
        Food.objects.filter(pk=self.food.pk).update(available=False)
        self.assertEqual(self.client.get(path).status_code, 409)

    def test_checkout_retry_and_changed_payload(self):
        self.login_customer()
        payload = self.order_payload(checkoutKey="13625270-a249-44cf-9f35-cd47a9123710")
        post = lambda: self.client.post("/api/customer/orders", payload, format="json")
        first = post()
        self.assertEqual(first.status_code, 201, first.content)
        self.assertEqual(post().json()["orderId"], first.json()["orderId"])
        payload["deliveryAddress"] = "Other address"
        self.assertEqual(post().status_code, 409)
        self.food.refresh_from_db()
        self.assertEqual(self.food.stock_quantity, 3)

    @override_settings(CASHFREE_ENABLED=False, CACHES={"default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "checkout-tabs"}})
    def test_two_tabs_share_recent_checkout_only(self):
        import uuid
        from datetime import timedelta
        self.login_customer()
        def submit():
            return self.client.post("/api/customer/orders", self.order_payload(
                checkoutKey=str(uuid.uuid4())), format="json")
        first = submit()
        self.assertEqual(first.status_code, 201, first.content)
        pk = first.json()["orderId"]
        self.assertEqual(submit().json()["orderId"], pk)
        self.food.refresh_from_db()
        self.assertEqual(self.food.stock_quantity, 3)
        Order.objects.filter(pk=pk).update(created_at=timezone.now()-timedelta(seconds=31))
        self.assertEqual(submit().status_code, 201)
        self.food.refresh_from_db()
        self.assertEqual(self.food.stock_quantity, 1)

    def test_scheduled_fee_cutoff_and_stale_date(self):
        from datetime import time, timedelta
        self.login_customer()
        DeliverySpeedOption.objects.filter(code="free_slot").update(price=5, slot_cutoff=time.min)
        payload = self.order_payload(deliveryOption="free_slot", scheduledDate="2000-01-01")
        self.assertEqual(self.client.post("/api/customer/orders", payload, format="json").status_code, 409)
        tomorrow = timezone.localdate() + timedelta(days=1)
        payload["scheduledDate"] = tomorrow.isoformat()
        response = self.client.post("/api/customer/orders", payload, format="json")
        order = Order.objects.get(pk=response.json()["orderId"])
        self.assertEqual((order.scheduled_date, order.delivery_fee), (tomorrow, 5))

    def test_pending_payment_releases_once_and_late_success_requires_refund(self):
        from datetime import timedelta
        from .views import _mark_cashfree_order_paid
        self.login_customer()
        with self.settings(CASHFREE_ENABLED=True, PAYMENT_HOLD_MINUTES=15), patch(
            "orders.views._cashfree_api", return_value={"payment_session_id": "local", "order_status": "ACTIVE"}
        ):
            response = self.client.post("/api/customer/orders", self.order_payload(), format="json")
            pk = response.json()["orderId"]
            Order.objects.filter(pk=pk).update(created_at=timezone.now()-timedelta(minutes=16))
            for _ in range(2):
                call_command("process_restaurant_orders", stdout=StringIO())
            self.food.refresh_from_db()
            self.assertEqual(self.food.stock_quantity, 5)
            order = Order.objects.get(pk=pk)
            self.assertEqual(order.status, Order.Status.PAYMENT_FAILED)
            self.assertEqual(_mark_cashfree_order_paid(pk, "late", order.gateway_amount), "refund")
            order.refresh_from_db()
            self.assertEqual(order.refund_status, "pending")

    @override_settings(CATALOG_REDIS_URL="redis://localhost")
    def test_category_cache_and_invalidation(self):
        from django.core.cache.backends.locmem import LocMemCache
        from .views import categories
        request = RequestFactory().get("/")
        with patch("orders.catalog_cache._cache", return_value=LocMemCache("catalog_test", {})):
            first = categories(request)
            with self.assertNumQueries(0):
                self.assertEqual(first.content, categories(request).content)
            with self.captureOnCommitCallbacks(execute=True):
                Category.objects.create(name="Fresh test category")
            self.assertContains(categories(request), "Fresh test category")

    def test_auth_login_me_logout_and_refresh_revocation(self):
        tokens = self.login_customer()
        me = self.client.get("/api/auth/me")
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["role"], AccountProfile.Role.CUSTOMER)

        logout = self.client.post(
            "/api/auth/logout",
            {"refreshToken": tokens["refreshToken"]},
            format="json",
        )
        self.assertEqual(logout.status_code, 200)
        refresh = self.client.post(
            "/api/auth/refresh",
            {"refresh": tokens["refreshToken"]},
            format="json",
        )
        self.assertEqual(refresh.status_code, 401)
        self.assertEqual(set(refresh.json()), {"detail"})

    def test_register_creates_customer_without_session_authentication(self):
        response = self.client.post(
            "/api/auth/register",
            {
                "fullname": "New Customer",
                "email": "new@example.test",
                "mobile": "9333333333",
                "password": "GoodPass!2026",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["redirect"], "/login.html")
        self.assertNotIn("sessionid", response.cookies)

    @override_settings(FIREBASE_AUTH_ENABLED=True)
    @patch(
        "orders.views._firebase_identity",
        return_value=(
            None,
            JsonResponse({"message": "Firebase sign-in could not be verified."}, status=401),
        ),
    )
    def test_invalid_firebase_token_is_rejected_by_register_and_login(self, _identity):
        registration = self.client.post(
            "/api/auth/register",
            {
                "fullname": "Unverified Customer",
                "email": "unverified@example.test",
                "mobile": "9333333333",
                "firebaseIdToken": "invalid-token",
                "loginImmediately": True,
            },
            format="json",
        )
        self.assertEqual(registration.status_code, 401)
        self.assertFalse(
            get_user_model().objects.filter(email="unverified@example.test").exists()
        )

        login = self.client.post(
            "/api/auth/login",
            {"firebaseIdToken": "invalid-token", "expectedRole": "customer"},
            format="json",
        )
        self.assertEqual(login.status_code, 401)

    @override_settings(FIREBASE_AUTH_ENABLED=True)
    @patch(
        "orders.views._firebase_identity",
        return_value=({"uid": "verified-google-user", "email": "google@example.test"}, None),
    )
    def test_google_registration_returns_tokens_for_immediate_login(self, _identity):
        response = self.client.post(
            "/api/auth/register",
            {
                "fullname": "Google Customer",
                "email": "google@example.test",
                "mobile": "9333333333",
                "firebaseIdToken": "verified-token",
                "loginImmediately": True,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.json())
        self.assertIn("accessToken", response.json())
        self.assertIn("refreshToken", response.json())
        self.assertNotEqual(response.json()["redirect"], "/login.html")
        self.assertEqual(
            AccountProfile.objects.get(user__email="google@example.test").firebase_uid,
            "verified-google-user",
        )

    def test_public_menu_returns_absolute_image_url(self):
        response = self.client.get("/api/customer/foods")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()[0]["image"], "https://images.example.test/meal.png"
        )
        self.assertEqual(response.json()[0]["variants"][0]["id"], "large")
        self.assertEqual(response.json()[0]["addons"][0]["id"], "cheese")

    def test_food_list_requires_location_only_for_v2_clients(self):
        legacy = self.client.get("/api/customer/foods")
        self.assertEqual(legacy.status_code, 200)
        self.assertIsInstance(legacy.json(), list)
        self.assertTrue(any(item["id"] == self.food.id for item in legacy.json()))

        modern = self.client.get("/api/customer/foods?v=2")
        self.assertEqual(modern.status_code, 200)
        self.assertEqual(
            modern.json(), {"foods": [], "location_required": True}
        )

        direct_menu = self.client.get(
            f"/api/customer/foods?restaurantId={self.restaurant.id}&v=2"
        )
        self.assertEqual(direct_menu.status_code, 200)
        self.assertIsInstance(direct_menu.json(), list)
        self.assertTrue(
            any(item["id"] == self.food.id for item in direct_menu.json())
        )

    @override_settings(CUSTOMER_DISCOVERY_RADIUS_KM=8)
    def test_food_radius_filters_inside_outside_and_missing_coordinates(self):
        self.restaurant.latitude = Decimal("28.613900")
        self.restaurant.longitude = Decimal("77.209000")
        self.restaurant.save(update_fields=["latitude", "longitude"])

        inside = self.client.get(
            "/api/customer/foods?latitude=28.600000&longitude=77.200000&v=2"
        )
        self.assertEqual(inside.status_code, 200)
        self.assertTrue(any(item["id"] == self.food.id for item in inside.json()))

        self.restaurant.latitude = Decimal("30.000000")
        self.restaurant.longitude = Decimal("77.200000")
        self.restaurant.save(update_fields=["latitude", "longitude"])
        outside = self.client.get(
            "/api/customer/foods?latitude=28.600000&longitude=77.200000&v=2"
        )
        self.assertEqual(outside.status_code, 200)
        self.assertFalse(any(item["id"] == self.food.id for item in outside.json()))

        self.restaurant.latitude = None
        self.restaurant.longitude = None
        self.restaurant.save(update_fields=["latitude", "longitude"])
        missing_coordinates = self.client.get(
            "/api/customer/foods?latitude=28.600000&longitude=77.200000&v=2"
        )
        self.assertEqual(missing_coordinates.status_code, 200)
        self.assertFalse(
            any(item["id"] == self.food.id for item in missing_coordinates.json())
        )

    @override_settings(CUSTOMER_DISCOVERY_RADIUS_KM=8)
    def test_distance_payload_is_additive_and_nearest_first(self):
        self.restaurant.latitude = Decimal("28.613900")
        self.restaurant.longitude = Decimal("77.209000")
        self.restaurant.city = "Distance City"
        self.restaurant.save(update_fields=["latitude", "longitude", "city"])
        farther_restaurant = Restaurant.objects.create(
            name="Farther Kitchen",
            email="farther@example.test",
            approved=True,
            accepting_orders=True,
            latitude=Decimal("28.620000"),
            longitude=Decimal("77.209000"),
            city="Distance City",
        )
        farther_food = Food.objects.create(
            restaurant=farther_restaurant,
            category=self.category,
            name="Farther meal",
            price=Decimal("120.00"),
            stock_quantity=Decimal("5"),
        )
        query = "?latitude=28.613900&longitude=77.209000&v=2"

        restaurants_response = self.client.get("/api/customer/restaurants" + query)
        self.assertEqual(restaurants_response.status_code, 200)
        restaurants_payload = restaurants_response.json()
        self.assertEqual(set(restaurants_payload), {"restaurants"})
        restaurant_items = restaurants_payload["restaurants"]
        self.assertEqual(
            [item["id"] for item in restaurant_items],
            [self.restaurant.id, farther_restaurant.id],
        )
        self.assertEqual(restaurant_items[0]["distance_km"], 0.0)
        self.assertGreater(
            restaurant_items[1]["distance_km"], restaurant_items[0]["distance_km"]
        )
        self.assertIn("distanceKm", restaurant_items[0])

        paged = self.client.get("/api/customer/restaurants" + query + "&page=1")
        self.assertEqual([r["id"] for r in paged.json()["restaurants"]],
                         [self.restaurant.id, farther_restaurant.id])
        foods_response = self.client.get("/api/customer/foods" + query)
        self.assertEqual(foods_response.status_code, 200)
        foods_payload = foods_response.json()
        self.assertIsInstance(foods_payload, list)
        self.assertEqual(
            [item["id"] for item in foods_payload],
            [self.food.id, farther_food.id],
        )
        self.assertEqual(foods_payload[0]["distance_km"], 0.0)
        self.assertGreater(
            foods_payload[1]["distance_km"], foods_payload[0]["distance_km"]
        )

        popular_response = self.client.get("/api/customer/foods/popular" + query)
        self.assertEqual(popular_response.status_code, 200)
        popular_payload = popular_response.json()
        self.assertTrue(all("distance_km" in item for item in popular_payload))

    @override_settings(CUSTOMER_DISCOVERY_RADIUS_KM=8)
    def test_restaurant_discovery_excludes_over_eight_km_and_missing_coordinates(self):
        self.restaurant.latitude = Decimal("28.600000")
        self.restaurant.longitude = Decimal("77.209000")
        self.restaurant.save(update_fields=["latitude", "longitude"])
        outside = Restaurant.objects.create(
            name="Outside Kitchen",
            email="outside@example.test",
            approved=True,
            accepting_orders=True,
            latitude=Decimal("28.673000"),
            longitude=Decimal("77.209000"),
        )
        Food.objects.create(
            restaurant=outside,
            category=self.category,
            name="Outside meal",
            price=Decimal("110.00"),
            stock_quantity=Decimal("5"),
        )
        missing = Restaurant.objects.create(
            name="Missing Coordinates Kitchen",
            email="missing-coordinates@example.test",
            approved=True,
            accepting_orders=True,
        )
        Food.objects.create(
            restaurant=missing,
            category=self.category,
            name="Missing coordinates meal",
            price=Decimal("110.00"),
            stock_quantity=Decimal("5"),
        )

        response = self.client.get(
            "/api/customer/restaurants?latitude=28.600000&longitude=77.209000&v=2"
        )
        self.assertEqual(response.status_code, 200)
        restaurant_items = response.json()["restaurants"]
        restaurant_ids = [item["id"] for item in restaurant_items]
        self.assertIn(self.restaurant.id, restaurant_ids)
        self.assertNotIn(outside.id, restaurant_ids)
        self.assertNotIn(missing.id, restaurant_ids)

    def test_bounded_catalog_and_search(self):
        self.restaurant.city = "PageTown"
        self.restaurant.save()
        for n in range(24):
            Food.objects.create(name=f"Roll {n:02}", restaurant=self.restaurant,
                                category=self.category, price=10, available=True)
        for n in range(13):
            shop = Restaurant.objects.create(name=f"Shop {n}", city="PageTown", latitude=26.80, longitude=82.73,
                approved=True, accepting_orders=True, email=f"r{n}@example.test")
            Food.objects.create(name="Soup", restaurant=shop, category=self.category, price=12)
        def get(path):
            response = self.client.get("/api/customer/" + path)
            self.assertEqual(response.status_code, 200)
            return response.json()
        url = "restaurants?latitude=26.8&longitude=82.73&shopCategory=meals&page="
        first, second = get(url+"1"), get(url+"2")
        self.assertEqual(len(first["restaurants"]), 12)
        self.assertEqual(len(second["restaurants"]), 2)
        self.assertEqual(len({r["id"] for r in first["restaurants"] + second["restaurants"]}), 14)
        menu = f"foods?restaurantId={self.restaurant.pk}&page="
        self.assertEqual(len(get(menu+"1")["foods"]), 20)
        self.assertEqual(len(get(menu+"2")["foods"]), 5)
        self.assertEqual(len(get(menu+"1&search=Roll")["foods"]), 15)
        self.assertEqual(get(menu+"1&search=Roll%2023")["foods"][0]["name"], "Roll 23")
        self.assertEqual(get("categories/"+self.category.slug+"?page=1")["nextPage"], 2)
        popular = "foods/popular?latitude=26.8&longitude=82.73&ranked=1"
        before = get(popular)
        self.assertEqual(len(before), 4)
        self.assertEqual(get(popular), before)
        Food.objects.filter(pk=before[0]["id"]).update(available=False)
        self.assertNotIn(before[0]["id"], [r["id"] for r in get(popular)])
        self.assertEqual(get("foods/popular?latitude=25&longitude=80&ranked=1"), [])

    def test_paging_keeps_pending_orders_and_full_totals(self):
        owner = get_user_model().objects.create_user(username="page-owner")
        AccountProfile.objects.create(user=owner, role=AccountProfile.Role.RESTAURANT, approved=True)
        self.restaurant.owner = owner
        self.restaurant.save()
        for i in range(26):
            Order.objects.create(restaurant=self.restaurant, customer=self.customer,
                status="completed" if i else "placed", customer_name="Sample", customer_phone="000",
                item_total=100, customer_total=110, restaurant_payout=95, commission_percentage=5,
                commission_amount=5, order_type="pickup")
        self.login_customer()
        path = "/api/customer/orders/history?page=1&group="
        self.assertEqual(len(self.client.get(path+"past").json()["orders"]), 10)
        self.assertEqual(len(self.client.get(path+"active").json()["orders"]), 1)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(owner).access_token}")
        url = "/api/restaurant/orders?page=1&revision="
        first = self.client.get(url).json()
        self.assertEqual(first["stats"]["total"], 26)
        self.assertEqual(first["stats"]["completed"], 25)
        self.assertEqual(len(first["orders"]), 21)
        self.assertTrue(any(row["status"] == "pending" for row in first["orders"]))
        self.assertTrue(self.client.get(url+first["revision"]).json()["unchanged"])
        self.assertEqual(len(self.client.get("/api/restaurant/orders?page=2").json()["orders"]), 6)
        oldest = Order.objects.filter(status="completed").order_by("created_at").first()
        searched = self.client.get(url + "&historySearch=" + str(oldest.pk)[:8]).json()
        self.assertEqual({o["status"] for o in searched["orders"]}, {"completed", "pending"})
        self.assertEqual(len(searched["orders"]), 2)
        self.assertEqual(searched["stats"]["total"], 26)

    def test_city_or_postcode_alone_cannot_select_a_delivery_area(self):
        for endpoint in ["foods", "restaurants", "foods/popular"]:
            result = self.client.get(f"/api/customer/{endpoint}?city=Town&pincode=272163&v=2")
            self.assertTrue(result.json()["location_required"])

    @override_settings(CUSTOMER_DISCOVERY_RADIUS_KM=5, CASHFREE_ENABLED=False, CACHES={"default":{"BACKEND":"django.core.cache.backends.locmem.LocMemCache","LOCATION":"pin-tests"}})
    def test_delivery_pin_required_and_range_checked_before_stock(self):
        self.login_customer()
        for lat, lng in [("", ""), ("26.846", "82.73")]:
            response = self.client.post("/api/customer/orders",
                self.order_payload(latitude=lat, longitude=lng), format="json")
            self.assertIn(response.status_code, [400,409])
        self.assertFalse(Order.objects.exists())
        self.food.refresh_from_db()
        self.assertEqual(self.food.stock_quantity, 5)
        result = self.client.post("/api/customer/orders",
            self.order_payload(latitude="26.844"), format="json")
        self.assertEqual(result.status_code, 201, result.content)

    def test_customer_food_detail_contains_legacy_image_and_options(self):
        response = self.client.get(f"/api/customer/foods/{self.food.id}")
        self.assertEqual(response.status_code, 200, response.json())
        payload = response.json()
        self.assertEqual(payload["id"], self.food.id)
        self.assertEqual(payload["image"], self.food.image)
        self.assertEqual(payload["images"], [{"id": "legacy", "url": self.food.image}])
        self.assertEqual(payload["description"], self.food.description)
        self.assertEqual(payload["variants"][0]["id"], "large")
        self.assertEqual(payload["addons"][0]["id"], "cheese")

    def test_api_errors_use_detail_and_cart_endpoint_is_removed(self):
        unauthorized = self.client.get("/api/customer/orders/history")
        self.assertEqual(unauthorized.status_code, 401)
        self.assertEqual(set(unauthorized.json()), {"detail"})

        cart = self.client.post("/api/customer/cart", {"items": []}, format="json")
        self.assertEqual(cart.status_code, 404)
        self.assertEqual(set(cart.json()), {"detail"})

    def test_quote_and_order_prices_are_calculated_from_database(self):
        self.login_customer()
        payload = self.order_payload()

        quote = self.client.post("/api/customer/checkout/quote", payload, format="json")
        quote_data = quote.json()
        self.assertEqual(quote.status_code, 200, quote_data)
        self.assertEqual(quote_data["itemTotal"], 270.0)
        self.assertEqual(quote_data["customerTotal"], 300.0)

        created = self.client.post("/api/customer/orders", payload, format="json")
        created_data = created.json()
        self.assertEqual(created.status_code, 201, created_data)
        order = Order.objects.get(pk=created_data["orderId"])
        line = OrderItem.objects.get(order=order)
        self.assertEqual(order.item_total, Decimal("270.00"))
        self.assertEqual(line.unit_price, Decimal("135.00"))
        self.assertEqual(line.variant_id, "large")
        self.assertEqual(line.addons[0]["id"], "cheese")
        self.assertEqual(self.food.__class__.objects.get(pk=self.food.pk).stock_quantity, 3)

    def test_slow_delivery_is_free_below_at_and_above_threshold(self):
        self.login_customer()
        cases = ((1, 120.0, 10.0, 120.0), (2, 240.0, 0.0, 0.0), (3, 360.0, 0.0, 0.0))

        for quantity, subtotal, expected_fee, amount_until_free in cases:
            with self.subTest(quantity=quantity):
                payload = self.order_payload(
                    deliveryOption=DeliverySpeedOption.Code.SLOW,
                    deliveryFee=0,
                    items=[
                        {
                            "foodId": self.food.id,
                            "variantId": "large",
                            "quantity": quantity,
                        }
                    ],
                )
                response = self.client.post(
                    "/api/customer/checkout/quote", payload, format="json"
                )
                self.assertEqual(response.status_code, 200, response.json())
                quote = response.json()
                self.assertEqual(quote["itemTotal"], subtotal)
                self.assertEqual(quote["deliveryFee"], expected_fee)
                slow_option = next(
                    option
                    for option in quote["deliveryOptions"]
                    if option["code"] == DeliverySpeedOption.Code.SLOW
                )
                self.assertEqual(
                    slow_option["amountUntilFree"], amount_until_free
                )
                self.assertEqual(slow_option["isFree"], expected_fee == 0)

    def test_slow_delivery_with_blank_threshold_never_becomes_free(self):
        self.login_customer()
        slow = DeliverySpeedOption.objects.get(
            code=DeliverySpeedOption.Code.SLOW
        )
        slow.free_above_amount = None
        slow.save(update_fields=["free_above_amount"])
        payload = self.order_payload(
            deliveryOption=DeliverySpeedOption.Code.SLOW,
            items=[
                {
                    "foodId": self.food.id,
                    "variantId": "large",
                    "quantity": 3,
                }
            ],
        )

        response = self.client.post(
            "/api/customer/checkout/quote", payload, format="json"
        )

        self.assertEqual(response.status_code, 200, response.json())
        self.assertEqual(response.json()["deliveryFee"], 10.0)

    def test_free_slot_order_saves_zero_price_and_time_text(self):
        self.login_customer()
        payload = self.order_payload(
            deliveryOption=DeliverySpeedOption.Code.FREE_SLOT,
            deliveryFee=999,
        )

        response = self.client.post(
            "/api/customer/orders", payload, format="json"
        )

        self.assertEqual(response.status_code, 201, response.json())
        order = Order.objects.get(pk=response.json()["orderId"])
        self.assertEqual(order.delivery_fee, Decimal("0.00"))
        self.assertEqual(
            order.delivery_option, DeliverySpeedOption.Code.FREE_SLOT
        )
        self.assertEqual(order.delivery_time_text, "2pm-4pm")

    def test_pickup_does_not_require_or_charge_a_delivery_option(self):
        self.login_customer()
        payload = self.order_payload(orderType=Order.OrderType.PICKUP)
        payload.pop("deliveryOption")

        quote = self.client.post(
            "/api/customer/checkout/quote", payload, format="json"
        )

        self.assertEqual(quote.status_code, 200, quote.json())
        self.assertEqual(quote.json()["deliveryFee"], 0.0)
        self.assertEqual(quote.json()["deliveryOption"], "")
        created = self.client.post(
            "/api/customer/orders", payload, format="json"
        )
        self.assertEqual(created.status_code, 201, created.json())
        order = Order.objects.get(pk=created.json()["orderId"])
        self.assertEqual(order.delivery_fee, Decimal("0.00"))
        self.assertEqual(order.delivery_option, "")

    def test_delivery_is_unavailable_when_all_options_are_disabled(self):
        self.login_customer()
        DeliverySpeedOption.objects.update(is_enabled=False)
        payload = self.order_payload()

        pickup_quote = self.client.post(
            "/api/customer/checkout/quote",
            dict(payload, orderType=Order.OrderType.PICKUP),
            format="json",
        )
        delivery_quote = self.client.post(
            "/api/customer/checkout/quote", payload, format="json"
        )

        self.assertEqual(pickup_quote.status_code, 200, pickup_quote.json())
        self.assertEqual(pickup_quote.json()["deliveryOptions"], [])
        self.assertEqual(delivery_quote.status_code, 400)

    def test_existing_order_without_delivery_snapshot_still_loads(self):
        self.login_customer()
        order = Order.objects.create(
            customer=self.customer,
            restaurant=self.restaurant,
            customer_name="Test Customer",
            customer_email=self.customer.email,
            customer_phone="9000000000",
            delivery_address="12 Main Road, Delhi",
            order_type=Order.OrderType.DELIVERY,
            status=Order.Status.COMPLETED,
            item_total=Decimal("100.00"),
            commission_percentage=Decimal("5.00"),
            commission_amount=Decimal("5.00"),
            delivery_fee=Decimal("20.00"),
            customer_total=Decimal("130.00"),
            restaurant_payout=Decimal("95.00"),
        )

        response = self.client.get(f"/api/customer/orders/{order.pk}")

        self.assertEqual(response.status_code, 200, response.json())
        self.assertEqual(response.json()["deliveryFee"], 20.0)
        self.assertEqual(response.json()["deliveryOption"], "")
        self.assertEqual(response.json()["deliveryTimeText"], "")

    def test_order_rejects_unknown_addons_and_overall_stock_excess(self):
        self.login_customer()
        invalid_addon = self.order_payload(
            items=[
                {
                    "foodId": self.food.id,
                    "variantId": "large",
                    "addonIds": ["not-a-real-addon"],
                    "quantity": 1,
                }
            ]
        )
        response = self.client.post(
            "/api/customer/orders", invalid_addon, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("detail", response.json())
        self.assertEqual(Order.objects.count(), 0)

        duplicate_lines = self.order_payload(
            items=[
                {"foodId": self.food.id, "variantId": "large", "quantity": 3},
                {"foodId": self.food.id, "variantId": "large", "quantity": 3},
            ]
        )
        response = self.client.post(
            "/api/customer/orders", duplicate_lines, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(
            Food.objects.get(pk=self.food.pk).stock_quantity, Decimal("5")
        )

    @override_settings(CASHFREE_ENABLED=True, CASHFREE_SECRET_KEY="test-webhook-secret")
    def test_cashfree_webhook_requires_and_verifies_signature(self):
        body = json.dumps({"data": {"order": {}, "payment": {}}}).encode()
        invalid = self.client.generic(
            "POST",
            "/api/payments/cashfree/webhook",
            body,
            content_type="application/json",
            HTTP_X_WEBHOOK_TIMESTAMP="123",
            HTTP_X_WEBHOOK_SIGNATURE="invalid",
        )
        self.assertEqual(invalid.status_code, 401)
        self.assertEqual(set(invalid.json()), {"detail"})

        timestamp = "123"
        signature = base64.b64encode(
            hmac.new(
                b"test-webhook-secret",
                timestamp.encode() + body,
                hashlib.sha256,
            ).digest()
        ).decode()
        verified = self.client.generic(
            "POST",
            "/api/payments/cashfree/webhook",
            body,
            content_type="application/json",
            HTTP_X_WEBHOOK_TIMESTAMP=timestamp,
            HTTP_X_WEBHOOK_SIGNATURE=signature,
        )
        self.assertEqual(verified.status_code, 200)
        self.assertEqual(verified.json(), {"received": True})

    def test_docs_and_health_endpoints_are_available(self):
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/api/docs/").status_code, 200)
        schema = self.client.get("/api/schema/")
        self.assertEqual(schema.status_code, 200)
        self.assertIn(b"/api/auth/login", schema.content)

    def test_restaurant_certificate_routes_resolve_and_return_absolute_urls(self):
        user_model = get_user_model()
        owner = user_model.objects.create_user(
            username="certificate-owner@example.test",
            email="certificate-owner@example.test",
            first_name="Test Restaurant",
            password="SafePassword!2026",
        )
        restaurant = Restaurant.objects.create(
            owner=owner,
            name="Test Restaurant",
            email="certificate-restaurant@example.test",
            owner_name="Sample Owner",
            address="Sample Street",
            fssai_number="12345678901234",
            approved=True,
            certificate_issued_at=timezone.now(),
        )
        AccountProfile.objects.create(
            user=owner,
            role=AccountProfile.Role.RESTAURANT,
            approved=True,
        )
        access_token = RefreshToken.for_user(owner).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token}")

        response = self.client.get("/api/restaurant/certificate")
        self.assertEqual(response.status_code, 200, response.json())
        self.assertEqual(
            response.json()["downloadUrl"],
            f"http://testserver{reverse('restaurant-certificate-download')}",
        )
        self.assertEqual(
            response.json()["verificationUrl"],
            "http://testserver"
            + reverse(
                "verify-certificate",
                kwargs={"registration_number": restaurant.registration_number},
            ),
        )
        self.assertEqual([d["value"] for d in response.json()["partnerDetails"]],
                         ["Sample Owner", "Sample Street", "12345678901234"])
        self.assertIn("Retailer", response.json()["issuerDetails"])
        download = self.client.get(reverse("restaurant-certificate-download"))
        self.assertEqual(download.status_code, 200)
        self.assertTrue(download.content.startswith(b"%PDF"))

        verification = self.client.get(
            reverse(
                "verify-certificate",
                kwargs={"registration_number": restaurant.registration_number},
            )
        )
        self.assertEqual(verification.status_code, 200)
        self.assertTrue(verification.json()["verified"])


class RestaurantProductImageUploadTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        owner = user_model.objects.create_user(
            username="image-owner@example.test",
            email="image-owner@example.test",
            password="SafePassword!2026",
        )
        self.restaurant = Restaurant.objects.create(
            owner=owner,
            name="Image Test Kitchen",
            email="image-restaurant@example.test",
            approved=True,
        )
        AccountProfile.objects.create(
            user=owner,
            role=AccountProfile.Role.RESTAURANT,
            approved=True,
        )
        self.category = Category.objects.create(name="Image Test Meals")
        self.client = APIClient()
        token = RefreshToken.for_user(owner).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        self.media_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.media_dir.cleanup)
        media_settings = override_settings(MEDIA_ROOT=self.media_dir.name)
        media_settings.enable()
        self.addCleanup(media_settings.disable)

    def test_logo_and_report_downloads(self):
        for method in [self.client.post, self.client.put]:
            result = method("/api/restaurant/profile/logo", {"logo": self._png_upload()}, format="multipart")
            self.assertEqual(result.status_code, 200, result.content[:120])
            self.assertEqual(result.json()["logo"], self.client.get("/api/restaurant/profile").json()["logo"])
        for fmt, mime, signature in [("csv", "text/csv", b"Order,Name"), ("pdf", "application/pdf", b"%PDF")]:
            report = self.client.get("/api/restaurant/reports?format=" + fmt)
            self.assertEqual(report.status_code, 200)
            self.assertTrue(report["Content-Type"].startswith(mime))
            self.assertIn(signature, report.content)

    def test_remove_ordered_product_preserves_history(self):
        from .inventory import restore_order_stock
        product = Food.objects.create(restaurant=self.restaurant, category=self.category,
                                      name="Roll", price=40, stock_quantity=0)
        order = Order.objects.create(restaurant=self.restaurant, customer=self.restaurant.owner,
            customer_name="Test", customer_phone="111", order_type="pickup", item_total=40,
            commission_percentage=5, commission_amount=2, platform_fee=0, customer_total=40, restaurant_payout=38)
        line = OrderItem.objects.create(order=order, food=product, food_name="Roll", unit_price=40,
                                        quantity=1, line_total=40)
        endpoint = "/api/restaurant/products"
        result = self.client.delete(f"{endpoint}/{product.pk}")
        self.assertTrue(result.json()["archived"])
        self.assertEqual(self.client.get(endpoint).json(), [])
        restore_order_stock(order)
        product.refresh_from_db()
        self.assertTrue(product.archived)
        self.assertFalse(product.available)
        line.refresh_from_db()
        self.assertEqual(line.food_name, "Roll")

    def _png_upload(self, name="meal.png"):
        image = BytesIO()
        Image.new("RGB", (1, 1), color="red").save(image, format="PNG")
        return SimpleUploadedFile(name, image.getvalue(), content_type="image/png")

    def _product_data(self, **overrides):
        data = {
            "productName": "Uploaded meal",
            "productCategory": self.category.name,
            "quantityUnit": "piece",
            "productDescription": "",
            "productImage": "",
            "productPrice": "100",
            "stockQuantity": "",
            "variants": "",
            "addons": "",
        }
        data.update(overrides)
        return data

    def test_customer_food_payload_prefers_image_file_and_falls_back_to_legacy_url(self):
        uploaded_food = Food.objects.create(
            restaurant=self.restaurant,
            category=self.category,
            name="Uploaded cover",
            price=Decimal("100"),
        )
        uploaded_food.image_file.save(
            "uploaded.png",
            ContentFile(self._png_upload().read()),
            save=True,
        )
        legacy_food = Food.objects.create(
            restaurant=self.restaurant,
            category=self.category,
            name="Legacy cover",
            price=Decimal("100"),
            image="https://images.example.test/legacy-cover.png",
        )

        response = self.client.get("/api/customer/foods")

        self.assertEqual(response.status_code, 200, response.json())
        payload = {item["id"]: item for item in response.json()}
        uploaded_url = "http://testserver" + uploaded_food.image_file.url
        self.assertEqual(payload[uploaded_food.id]["image"], uploaded_url)
        self.assertEqual(payload[legacy_food.id]["image"], legacy_food.image)

    def test_duplicate_create_returns_original_food_for_same_client_request_id(self):
        request_id = "same-product-submit-uuid"
        first = self.client.post(
            "/api/restaurant/products",
            self._product_data(clientRequestId=request_id, productName="Original name"),
            format="multipart",
        )
        self.assertEqual(first.status_code, 201, first.json())

        duplicate = self.client.post(
            "/api/restaurant/products",
            self._product_data(clientRequestId=request_id, productName="Retry name"),
            format="multipart",
        )

        self.assertEqual(duplicate.status_code, 200, duplicate.json())
        self.assertEqual(duplicate.json()["id"], first.json()["id"])
        self.assertEqual(duplicate.json()["name"], "Original name")
        self.assertEqual(
            self.restaurant.foods.filter(client_request_id=request_id).count(), 1
        )

    def test_multi_upload_accepts_five_and_rejects_six_invalid_and_oversize(self):
        five_photos = self._product_data(
            productImageFiles=[self._png_upload(f"photo-{index}.png") for index in range(5)]
        )
        accepted = self.client.post(
            "/api/restaurant/products", five_photos, format="multipart"
        )
        self.assertEqual(accepted.status_code, 201, accepted.json())
        food = self.restaurant.foods.get(pk=accepted.json()["id"])
        self.assertEqual(food.images.count(), 5)
        self.assertEqual(
            food.image_file.name,
            food.images.order_by("position", "id").first().image_file.name,
        )

        six_photos = self._product_data(
            productImageFiles=[self._png_upload(f"extra-{index}.png") for index in range(6)]
        )
        rejected_count = self.client.post(
            "/api/restaurant/products", six_photos, format="multipart"
        )
        self.assertEqual(rejected_count.status_code, 400)
        self.assertEqual(self.restaurant.foods.count(), 1)

        invalid = self.client.post(
            "/api/restaurant/products",
            self._product_data(
                productImageFiles=[
                    SimpleUploadedFile(
                        "invalid.png", b"not a PNG image", content_type="image/png"
                    )
                ]
            ),
            format="multipart",
        )
        self.assertEqual(invalid.status_code, 400)

        oversized = self.client.post(
            "/api/restaurant/products",
            self._product_data(
                productImageFiles=[
                    SimpleUploadedFile(
                        "oversize.png",
                        b"\x89PNG\r\n\x1a\n" + b"x" * (3 * 1024 * 1024),
                        content_type="image/png",
                    )
                ]
            ),
            format="multipart",
        )
        self.assertEqual(oversized.status_code, 400)
        self.assertEqual(self.restaurant.foods.count(), 1)

    def test_remove_and_cover_change_deletes_only_selected_image(self):
        created = self.client.post(
            "/api/restaurant/products",
            self._product_data(
                productImageFiles=[
                    self._png_upload("first.png"),
                    self._png_upload("second.png"),
                    self._png_upload("third.png"),
                ]
            ),
            format="multipart",
        )
        self.assertEqual(created.status_code, 201, created.json())
        food = self.restaurant.foods.get(pk=created.json()["id"])
        images = list(food.images.order_by("position", "id"))
        first_path = images[0].image_file.path
        second_path = images[1].image_file.path
        third_path = images[2].image_file.path

        updated = self.client.put(
            f"/api/restaurant/products/{food.id}",
            {
                "removeImageIds": json.dumps([images[2].id]),
                "imageOrder": json.dumps([images[1].id, images[0].id]),
            },
            format="multipart",
        )

        self.assertEqual(updated.status_code, 200, updated.json())
        food.refresh_from_db()
        self.assertEqual(food.images.count(), 2)
        self.assertEqual(
            food.image_file.name,
            food.images.order_by("position", "id").first().image_file.name,
        )
        self.assertEqual(food.image_file.path, second_path)
        self.assertTrue(os.path.exists(first_path))
        self.assertTrue(os.path.exists(second_path))
        self.assertFalse(os.path.exists(third_path))

    def test_product_delete_removes_its_images_but_keeps_other_products_images(self):
        first = self.client.post(
            "/api/restaurant/products",
            self._product_data(
                productName="Delete these photos",
                productImageFiles=[
                    self._png_upload("delete-a.png"),
                    self._png_upload("delete-b.png"),
                ],
            ),
            format="multipart",
        )
        second = self.client.post(
            "/api/restaurant/products",
            self._product_data(
                productName="Keep these photos",
                productImageFiles=[
                    self._png_upload("keep-a.png"),
                    self._png_upload("keep-b.png"),
                ],
            ),
            format="multipart",
        )
        self.assertEqual(first.status_code, 201, first.json())
        self.assertEqual(second.status_code, 201, second.json())
        first_food = self.restaurant.foods.get(pk=first.json()["id"])
        second_food = self.restaurant.foods.get(pk=second.json()["id"])
        first_paths = [image.image_file.path for image in first_food.images.all()]
        second_paths = [image.image_file.path for image in second_food.images.all()]

        deleted = self.client.delete(f"/api/restaurant/products/{first_food.id}")

        self.assertEqual(deleted.status_code, 200, deleted.json())
        self.assertFalse(any(os.path.exists(path) for path in first_paths))
        self.assertTrue(all(os.path.exists(path) for path in second_paths))
        self.assertTrue(Food.objects.filter(pk=second_food.id).exists())

    def test_other_restaurants_product_cannot_be_edited_or_deleted(self):
        other_restaurant = Restaurant.objects.create(
            name="Another Kitchen",
            email="another-kitchen@example.test",
            approved=True,
            accepting_orders=True,
        )
        other_food = Food.objects.create(
            restaurant=other_restaurant,
            category=self.category,
            name="Protected meal",
            price=Decimal("100"),
        )

        edited = self.client.put(
            f"/api/restaurant/products/{other_food.id}",
            {"name": "Tampered", "price": "1"},
            format="json",
        )
        deleted = self.client.delete(f"/api/restaurant/products/{other_food.id}")

        self.assertEqual(edited.status_code, 404)
        self.assertEqual(deleted.status_code, 404)
        other_food.refresh_from_db()
        self.assertEqual(other_food.name, "Protected meal")
        self.assertTrue(Food.objects.filter(pk=other_food.id).exists())

    def test_product_create_and_update_accept_image_files_with_absolute_url(self):
        created = self.client.post(
            "/api/restaurant/products",
            self._product_data(productImageFile=self._png_upload()),
            format="multipart",
        )
        self.assertEqual(created.status_code, 201, created.json())
        self.assertTrue(created.json()["image"].startswith("http://testserver/media/food-images/"))
        food_id = created.json()["id"]

        updated = self.client.put(
            f"/api/restaurant/products/{food_id}",
            {
                "name": "Uploaded meal updated",
                "price": "120",
                "description": "",
                "quantityUnit": "piece",
                "variants": "[]",
                "addons": "[]",
                "stockQuantity": "",
                "productImageFile": self._png_upload("updated.png"),
            },
            format="multipart",
        )
        self.assertEqual(updated.status_code, 200, updated.json())
        self.assertTrue(
            updated.json()["image"].startswith("http://testserver/media/food-images/")
        )
        self.assertTrue(updated.json()["image"].endswith(".jpg"))
        updated_food = self.restaurant.foods.get(id=food_id)
        self.assertTrue(updated_food.image_file.name.startswith("food-images/"))
        self.assertEqual(updated_food.images.count(), 1)
        self.assertEqual(
            updated_food.images.first().image_file.name,
            updated_food.image_file.name,
        )
        listed = self.client.get("/api/restaurant/products")
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.json()[0]["image"], updated.json()["image"])

    def test_upload_is_normalized_and_replaced_file_is_deleted(self):
        pixels = Image.new("RGB", (500, 500))
        pixels.putdata([
            (random.randrange(256), random.randrange(256), random.randrange(256))
            for _ in range(500 * 500)
        ])
        source = BytesIO()
        pixels.save(source, format="PNG")
        source_bytes = source.getvalue()
        created = self.client.post(
            "/api/restaurant/products",
            self._product_data(productImageFile=SimpleUploadedFile("large.png", source_bytes, content_type="image/png")), format="multipart"
        )
        self.assertEqual(created.status_code, 201, created.json())
        food = self.restaurant.foods.get(pk=created.json()["id"])
        first_path = food.image_file.path
        self.assertTrue(first_path.endswith(".jpg"))
        self.assertLess(os.path.getsize(first_path), len(source_bytes))
        with Image.open(first_path) as saved:
            self.assertEqual(saved.format, "JPEG")
            self.assertLessEqual(max(saved.size), 1000)
        second = self.client.put(
            f"/api/restaurant/products/{food.id}",
            {"productImageFile": self._png_upload("replacement.png")}, format="multipart"
        )
        self.assertEqual(second.status_code, 200, second.json())
        self.assertFalse(os.path.exists(first_path))

    def test_product_delete_removes_its_image_file(self):
        created = self.client.post(
            "/api/restaurant/products",
            self._product_data(productImageFile=self._png_upload()), format="multipart"
        )
        food = self.restaurant.foods.get(pk=created.json()["id"])
        image_path = food.image_file.path
        deleted = self.client.delete(f"/api/restaurant/products/{food.id}")
        self.assertEqual(deleted.status_code, 200, deleted.json())
        self.assertFalse(os.path.exists(image_path))

    @override_settings(
        R2_ENABLED=False,
        STORAGES={
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        },
    )
    def test_default_storage_falls_back_to_local_filesystem_without_r2(self):
        from django.conf import settings
        from django.core.files.storage import default_storage
        self.assertFalse(settings.R2_ENABLED)
        self.assertEqual(default_storage.__class__.__name__, "FileSystemStorage")

    def test_media_endpoint_rejects_traversal_and_malformed_paths(self):
        request = RequestFactory().get("/media/")
        invalid_paths = [
            "food-images/../secret.jpg",
            "food-images/%2e%2e/secret.jpg",
            "food-images/%252e%252e/secret.jpg",
            "food-images\\..\\secret.jpg",
            "food-images/bad\x00name.jpg",
            "/food-images/image.jpg",
            "food-images//image.jpg",
            "food-images/",
        ]
        for path in invalid_paths:
            with self.subTest(path=repr(path)), self.assertRaises(Http404):
                uploaded_media(request, path)

    def test_media_endpoint_serves_valid_storage_path(self):
        from django.core.files.storage import default_storage
        key = default_storage.save("food-images/valid.jpg", ContentFile(b"image bytes"))
        response = uploaded_media(RequestFactory().get("/media/"), key)
        self.assertEqual(response.status_code, 200)
        response.close()

    def _png_header(self, width, height):
        dimensions = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
        chunk = b"IHDR" + dimensions
        return (
            b"\x89PNG\r\n\x1a\n"
            + struct.pack(">I", len(dimensions))
            + chunk
            + struct.pack(">I", zlib.crc32(chunk) & 0xFFFFFFFF)
        )

    def test_product_upload_rejects_decompression_bomb(self):
        response = self.client.post(
            "/api/restaurant/products",
            self._product_data(
                productImageFile=SimpleUploadedFile(
                    "huge.png", self._png_header(20000, 20000), content_type="image/png"
                )
            ),
            format="multipart",
        )
        self.assertEqual(response.status_code, 400)

    def test_product_upload_rejects_corrupt_and_zero_byte_images(self):
        corrupt = self.client.post(
            "/api/restaurant/products",
            self._product_data(
                productImageFile=SimpleUploadedFile(
                    "corrupt.png", b"\x89PNG\r\n\x1a\nnot a valid image", content_type="image/png"
                )
            ),
            format="multipart",
        )
        empty = self.client.post(
            "/api/restaurant/products",
            self._product_data(
                productImageFile=SimpleUploadedFile("empty.png", b"", content_type="image/png")
            ),
            format="multipart",
        )
        self.assertEqual(corrupt.status_code, 400)
        self.assertEqual(empty.status_code, 400)

    @override_settings(R2_ENABLED=True)
    def test_media_migration_dry_run_does_not_copy_or_delete_files(self):
        with tempfile.TemporaryDirectory() as media_dir:
            source_dir = os.path.join(media_dir, "source")
            target_dir = os.path.join(media_dir, "target")
            os.makedirs(os.path.join(source_dir, "food-images"))
            source_path = os.path.join(source_dir, "food-images", "old.jpg")
            with open(source_path, "wb") as source:
                source.write(b"legacy image")
            target = FileSystemStorage(location=target_dir)
            output = StringIO()
            with override_settings(
                MEDIA_ROOT=source_dir,
                STORAGES=self._local_migration_storages(target_dir),
            ):
                call_command("migrate_media_to_r2", "--dry-run", stdout=output)
            self.assertFalse(target.exists("food-images/old.jpg"))
            with open(source_path, "rb") as source:
                self.assertEqual(source.read(), b"legacy image")
            self.assertIn("Copied: 0", output.getvalue())
            self.assertIn("Would copy: 1", output.getvalue())

    @override_settings(R2_ENABLED=True)
    def test_media_migration_copies_to_target_and_keeps_local_file(self):
        self._assert_media_migration_copy_and_skip(preexisting=False)

    @override_settings(R2_ENABLED=True)
    def test_media_migration_skips_file_already_copied(self):
        self._assert_media_migration_copy_and_skip(preexisting=False, run_twice=True)

    @override_settings(R2_ENABLED=True)
    def test_media_migration_skips_existing_target_key(self):
        self._assert_media_migration_copy_and_skip(preexisting=True)

    def test_media_migration_disabled_r2_warns_without_copying(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source_dir = os.path.join(temp_dir, "source")
            target_dir = os.path.join(temp_dir, "target")
            os.makedirs(source_dir)
            source_path = os.path.join(source_dir, "old.jpg")
            with open(source_path, "wb") as source:
                source.write(b"legacy image")
            target = FileSystemStorage(location=target_dir)
            output = StringIO()
            with override_settings(
                R2_ENABLED=False,
                MEDIA_ROOT=source_dir,
                STORAGES=self._local_migration_storages(target_dir),
            ):
                call_command("migrate_media_to_r2", stdout=output)
            self.assertIn("R2 enabled nahi hai ya target source ke barabar hai, kuch copy nahi hua", output.getvalue())
            self.assertFalse(target.exists("old.jpg"))
            with open(source_path, "rb") as source:
                self.assertEqual(source.read(), b"legacy image")

    def test_media_migration_same_source_and_target_warns_without_copying(self):
        with tempfile.TemporaryDirectory() as source_dir:
            source_path = os.path.join(source_dir, "old.jpg")
            with open(source_path, "wb") as source:
                source.write(b"legacy image")
            target = FileSystemStorage(location=source_dir)
            output = StringIO()
            with override_settings(
                R2_ENABLED=True,
                MEDIA_ROOT=source_dir,
                STORAGES=self._local_migration_storages(source_dir),
            ):
                call_command("migrate_media_to_r2", stdout=output)
            self.assertIn("R2 enabled nahi hai ya target source ke barabar hai, kuch copy nahi hua", output.getvalue())
            with open(source_path, "rb") as source:
                self.assertEqual(source.read(), b"legacy image")
            self.assertTrue(target.exists("old.jpg"))

    def _assert_media_migration_copy_and_skip(self, preexisting, run_twice=False):
        with tempfile.TemporaryDirectory() as temp_dir:
            source_dir = os.path.join(temp_dir, "source")
            target_dir = os.path.join(temp_dir, "target")
            os.makedirs(os.path.join(source_dir, "food-images"))
            source_path = os.path.join(source_dir, "food-images", "old.jpg")
            with open(source_path, "wb") as source:
                source.write(b"legacy image")
            target = FileSystemStorage(location=target_dir)
            if preexisting:
                target.save("food-images/old.jpg", ContentFile(b"already there"))
            output = StringIO()
            with override_settings(
                MEDIA_ROOT=source_dir,
                STORAGES=self._local_migration_storages(target_dir),
            ):
                call_command("migrate_media_to_r2", stdout=output)
                if run_twice:
                    second_output = StringIO()
                    call_command("migrate_media_to_r2", stdout=second_output)
            self.assertTrue(target.exists("food-images/old.jpg"))
            with target.open("food-images/old.jpg", "rb") as copied:
                self.assertEqual(copied.read(), b"already there" if preexisting else b"legacy image")
            with open(source_path, "rb") as source:
                self.assertEqual(source.read(), b"legacy image")
            if preexisting:
                self.assertIn("skipped: 1", output.getvalue())
            else:
                self.assertIn("Copied: 1", output.getvalue())
            if run_twice:
                self.assertIn("skipped: 1", second_output.getvalue())

    def _local_migration_storages(self, location):
        return {
            "default": {
                "BACKEND": "django.core.files.storage.FileSystemStorage",
                "OPTIONS": {"location": location},
            },
            "staticfiles": {
                "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
            },
        }

    def test_existing_url_only_food_still_returns_legacy_url(self):
        food = Food.objects.create(
            restaurant=self.restaurant, category=self.category, name="Legacy",
            price=Decimal("100"), image="https://images.example.test/legacy.png"
        )
        response = self.client.get("/api/restaurant/products")
        self.assertEqual(response.status_code, 200)
        payload = next(item for item in response.json() if item["id"] == food.id)
        self.assertEqual(payload["image"], food.image)

    def test_product_create_keeps_url_image_flow(self):
        image_url = "https://images.example.test/legacy-meal.png"
        response = self.client.post(
            "/api/restaurant/products",
            self._product_data(productImage=image_url),
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.json())
        self.assertEqual(response.json()["image"], image_url)
        food = self.restaurant.foods.get(id=response.json()["id"])
        self.assertEqual(food.image, image_url)
        self.assertFalse(food.image_file)

    def test_product_upload_rejects_invalid_image_signature(self):
        response = self.client.post(
            "/api/restaurant/products",
            self._product_data(
                productImageFile=SimpleUploadedFile(
                    "not-an-image.png",
                    b"not a png image",
                    content_type="image/png",
                )
            ),
            format="multipart",
        )
        self.assertEqual(response.status_code, 400)

    def test_product_upload_rejects_files_over_three_megabytes(self):
        response = self.client.post(
            "/api/restaurant/products",
            self._product_data(
                productImageFile=SimpleUploadedFile(
                    "large.png",
                    b"\x89PNG\r\n\x1a\n" + b"x" * (3 * 1024 * 1024),
                    content_type="image/png",
                )
            ),
            format="multipart",
        )
        self.assertEqual(response.status_code, 400)
