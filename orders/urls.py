from django.urls import path
from . import views
from .api import AuthTokenRefreshView, legacy_api
from .streaming import restaurant_order_events


from . import rewards

urlpatterns = [
    path("customer/rewards", legacy_api(rewards.dashboard, ["GET", "POST"])),
    path("config/public", legacy_api(views.public_client_config, ["GET"])),
    path("auth/register", legacy_api(views.auth_register, ["POST"], "register")),
    path("auth/login", legacy_api(views.auth_login, ["POST"], "login")),
    path("auth/logout", legacy_api(views.auth_logout, ["POST"])),
    path("auth/refresh", AuthTokenRefreshView.as_view()),
    path("auth/me", legacy_api(views.auth_me, ["GET"])),
    path("restaurant/register", legacy_api(views.restaurant_register, ["POST"], "register")),
    path(
        "restaurant/certificate",
        legacy_api(views.restaurant_certificate, ["GET"]),
    ),
    path(
        "restaurant/certificate/download",
        legacy_api(views.restaurant_certificate_download, ["GET"]),
        name="restaurant-certificate-download",
    ),
    path(
        "certificate/verify/<str:registration_number>",
        legacy_api(views.verify_certificate, ["GET"]),
        name="verify-certificate",
    ),
    path("delivery/register", legacy_api(views.delivery_register, ["POST"], "register")),
    path("customer/categories", legacy_api(views.categories, ["GET"])),
    path("customer/categories/<slug:slug>", legacy_api(views.category_detail, ["GET"])),
    path("customer/foods/popular", legacy_api(views.popular_foods, ["GET"])),
    path("customer/restaurants", legacy_api(views.customer_restaurants, ["GET"])),
    path("customer/restaurants/<int:restaurant_id>", legacy_api(views.customer_restaurant_detail, ["GET"])),
    path("customer/foods/<int:food_id>", legacy_api(views.customer_food_detail, ["GET"])),
    path("customer/foods", legacy_api(views.foods, ["GET"])),
    path("customer/checkout/quote", legacy_api(views.checkout_quote, ["POST"])),
    path("customer/orders", legacy_api(views.create_order, ["POST"], "checkout")),
    path("customer/orders/<uuid:order_id>/payment-status", legacy_api(views.cashfree_payment_status, ["GET"], "payment")),
    path("customer/orders/<uuid:order_id>/reorder", legacy_api(views.reorder_preview, ["GET"])),
    path("customer/orders/history", legacy_api(views.customer_order_history, ["GET"])),
    path("customer/orders/current", legacy_api(views.current_order, ["GET"])),
    path("customer/orders/<uuid:order_id>", legacy_api(views.order_detail, ["GET"])),
    path("customer/orders/<uuid:order_id>/cancel", legacy_api(views.cancel_order, ["POST", "PUT"], "cancel")),
    path("restaurant/profile", legacy_api(views.restaurant_profile, ["GET", "PUT"])),
    path("restaurant/profile/logo", legacy_api(views.restaurant_profile_logo, ["POST", "PUT"])),
    path("restaurant/settings", legacy_api(views.restaurant_settings, ["GET", "PUT"])),
    path("restaurant/dashboard", legacy_api(views.restaurant_dashboard, ["GET"])),
    path("restaurant/reports", legacy_api(views.restaurant_reports, ["GET"])),
    path(
        "restaurant/orders/events",
        restaurant_order_events,
        name="restaurant-order-events",
    ),
    path("restaurant/products", legacy_api(views.restaurant_products, ["GET", "POST"])),
    path("restaurant/products/<int:food_id>", legacy_api(views.restaurant_product_detail, ["PUT", "DELETE"])),
    path("restaurant/products/<int:food_id>/images/<int:image_id>", legacy_api(views.restaurant_product_image_detail, ["DELETE"])),
    path("restaurant/orders", legacy_api(views.restaurant_orders, ["GET"])),
    path("restaurant/orders/<uuid:order_id>", legacy_api(views.restaurant_update_order, ["PUT", "POST"])),
    path("restaurant/orders/<uuid:order_id>/confirm-pickup", legacy_api(views.restaurant_confirm_pickup, ["POST"], "handover")),
    path("delivery/profile", legacy_api(views.delivery_profile, ["GET"])),
    path("delivery/location", legacy_api(views.delivery_location, ["GET", "POST", "DELETE"])),
    path("delivery/dashboard", legacy_api(views.delivery_dashboard, ["GET"])),
    path("delivery/orders/available", legacy_api(views.delivery_available_orders, ["GET"])),
    path("delivery/orders/current", legacy_api(views.delivery_current_order, ["GET"])),
    path("delivery/orders/<uuid:order_id>/location", legacy_api(views.delivery_update_location, ["POST", "DELETE"])),
    path("delivery/orders/<uuid:order_id>/accept", legacy_api(views.delivery_accept_order, ["POST", "PUT"])),
    path("delivery/orders/<uuid:order_id>/status", legacy_api(views.delivery_update_status, ["POST", "PUT"], "handover")),
    path("delivery/orders/<uuid:order_id>/complete", legacy_api(views.delivery_complete_order, ["POST", "PUT"], "handover")),
    path("payments/cashfree/webhook", legacy_api(views.cashfree_webhook, ["POST"], no_auth=True), name="cashfree-webhook"),
]
