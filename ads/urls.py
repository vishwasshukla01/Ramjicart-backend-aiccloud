from django.urls import path

from . import views


urlpatterns = [
    path("ads", views.public_ads, name="public-ads"),
    path("ads/<int:ad_id>/events", views.track_event, name="ad-track-event"),
    path("ads/<int:ad_id>/unlike", views.unlike_ad, name="ad-unlike"),
    path("admin/ads", views.admin_ads, name="admin-ads"),
    path("admin/ads/dashboard", views.admin_dashboard, name="admin-ads-dashboard"),
    path("admin/ads/<int:ad_id>", views.admin_ad_detail, name="admin-ad-detail"),
    path("admin/ads/<int:ad_id>/payment", views.admin_confirm_payment, name="admin-ad-payment"),
    path("admin/ads/<int:ad_id>/<str:action>", views.admin_ad_action, name="admin-ad-action"),
]
