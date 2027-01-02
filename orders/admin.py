from django import forms
from django.contrib import admin
from django.contrib.admin.models import LogEntry
from django.utils.html import format_html

from .models import (
    AccountProfile,
    Category,
    DeliverySpeedOption,
    Food,
    FoodImage,
    DailyOrderSequence,
    Order,
    OrderItem,
    PricingSettings,
    Restaurant,
)


admin.site.site_header = "Ramjicart administration"
admin.site.site_title = "Ramjicart"
admin.site.index_title = "Business overview"
admin.site.index_template = "ramjicart/index.html"


class PagedAdmin(admin.ModelAdmin):
    list_per_page = 40
    show_full_result_count = False


class RecordAdmin(PagedAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(LogEntry)
class ActivityAdmin(RecordAdmin):
    list_display = ("action_time", "user", "content_type", "object_repr", "action_flag")
    list_select_related = ("user", "content_type")
    list_filter = ("action_flag", "action_time", "content_type")
    search_fields = ("user__username", "object_repr", "object_id")
    ordering = ("-action_time",)


@admin.register(DailyOrderSequence)
class SequenceAdmin(RecordAdmin):
    list_display = ("day", "last_number")
    ordering = ("-day",)


@admin.register(OrderItem)
class ItemAdmin(RecordAdmin):
    list_display = ("order", "food_name", "variant_name", "quantity", "unit_price", "line_total")
    list_select_related = ("order",)
    search_fields = ("order__id", "food_name", "variant_name")
    ordering = ("-pk",)


@admin.register(FoodImage)
class ImageAdmin(RecordAdmin):
    list_display = ("food", "position", "image_file", "created_at")
    list_select_related = ("food", "food__restaurant")
    search_fields = ("food__name", "food__restaurant__name")


@admin.register(AccountProfile)
class AccountProfileAdmin(PagedAdmin):
    list_select_related = ("user",)
    ordering = ("-created_at",)
    list_display = ("user", "role", "phone", "approved", "location_updated_at", "created_at")
    list_filter = ("role", "approved")
    search_fields = ("user__email", "user__first_name", "phone")
    readonly_fields = ("user", "role", "phone", "created_at", "latitude", "longitude", "location_updated_at")


@admin.register(Restaurant)
class RestaurantAdmin(PagedAdmin):
    raw_id_fields = ("owner",)
    list_display = (
        "name",
        "email",
        "registration_number",
        "approved",
        "city",
        "accepting_orders",
        "order_mode",
        "rating",
        "delivery_time",
        "commission_percentage",
        "max_commission_percentage",
    )
    list_filter = ("approved", "accepting_orders")
    search_fields = (
        "name",
        "email",
        "phone",
        "registration_number",
        "nearby_landmark",
        "market",
        "city",
        "pincode",
    )
    fieldsets = (
        (
            "Restaurant",
            {
                "fields": (
                    "owner",
                    "name",
                    "owner_name",
                    "fssai_number",
                    "email",
                    "registration_number",
                    "certificate_issued_at",
                    "phone",
                    "address",
                    "nearby_landmark",
                    "market",
                    "city",
                    "pincode",
                    "latitude",
                    "longitude",
                    "logo",
                    "rating",
                    "delivery_time",
                )
            },
        ),
        (
            "Approval and commission",
            {
                "fields": (
                    "approved",
                    "accepting_orders",
                    "opening_hours_enabled",
                    "opens_at",
                    "closes_at",
                    "order_notifications",
                    "order_sound",
                    "created_at",
                    "commission_percentage",
                    "max_commission_percentage",
                    "order_mode",
                    ("pickup_commission_percent", "pickup_processing_fee"),
                    ("delivery_commission_percent", "delivery_processing_fee"),
                )
            },
        ),
    )
    readonly_fields = ("registration_number", "certificate_issued_at", "created_at")


@admin.register(PricingSettings)
class PricingSettingsAdmin(admin.ModelAdmin):
    list_display = (
        "delivery_fee",
        "pickup_platform_fee",
        "delivery_platform_fee",
        "minimum_commission",
        "updated_at",
    )
    fields = ("delivery_fee", "pickup_platform_fee", "delivery_platform_fee", "minimum_commission")

    def has_add_permission(self, request):
        return super().has_add_permission(request) and not PricingSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(DeliverySpeedOption)
class DeliverySpeedOptionAdmin(admin.ModelAdmin):
    list_display = ("code", "price", "time_text", "is_enabled")
    ordering = ("code",)
    readonly_fields = ("code",)

    def get_fields(self, request, obj=None):
        fields = ["code", "price", "time_text", "is_enabled"]
        if obj is None or obj.code == DeliverySpeedOption.Code.SLOW:
            fields.append("free_above_amount")
        if obj and obj.code == DeliverySpeedOption.Code.FREE_SLOT:
            fields.append("slot_cutoff")
        return fields

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Food)
class FoodAdmin(PagedAdmin):
    list_select_related = ("restaurant", "category")
    autocomplete_fields = ("restaurant", "category")
    readonly_fields = ("client_request_id",)
    ordering = ("-pk",)
    list_display = ("name", "restaurant", "category", "price", "quantity_unit", "stock_quantity", "available")
    list_filter = ("available", "quantity_unit", "category")
    search_fields = ("name", "restaurant__name")


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "is_active", "sort_order")
    list_filter = ("is_active",)
    search_fields = ("name", "slug")
    prepopulated_fields = {"slug": ("name",)}
    ordering = ("sort_order", "name")


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    can_delete = False
    readonly_fields = ("food", "food_name", "variant_name", "variant_id", "addons", "unit_price", "quantity", "line_total")

    def has_add_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("food", "food__restaurant")


class OrderOperationsForm(forms.ModelForm):
    class Meta:
        model = Order
        fields = ["settlement_status", "settlement_reference", "review_reason", "review_note"]

    def clean(self):
        data = super().clean()
        if data.get("settlement_status") == Order.SettlementStatus.SETTLED:
            if not data.get("settlement_reference"):
                self.add_error("settlement_reference", "Enter the receipt or payment reference.")
            if self.instance.status != Order.Status.COMPLETED:
                self.add_error("settlement_status", "Only completed orders can be marked settled.")
        if data.get("review_reason") and not data.get("review_note"):
            self.add_error("review_note", "Record the reason or resolution.")
        return data


@admin.register(Order)
class OrderAdmin(PagedAdmin):
    form = OrderOperationsForm
    list_select_related = ("restaurant", "delivery_partner", "delivery_partner__user")
    list_display = (
        "reference", "created_at", "restaurant", "order_type", "status",
        "delivery_partner", "customer_total", "gateway_payment_status",
        "refund_status", "settlement_status",
    )
    list_filter = (
        "created_at", "status", "order_type", "delivery_option", "scheduled_date", "review_reason",
        "gateway_payment_status", "refund_status", "settlement_status",
    )
    search_fields = (
        "id", "customer_name", "customer_phone", "customer_email",
        "restaurant__name", "delivery_partner__user__email",
        "cashfree_order_id", "cashfree_payment_id", "refund_id", "settlement_reference",
    )
    search_help_text = "Search by order ID, customer, restaurant, partner email or payment reference."
    exclude = ("cashfree_payment_session_id", "confirmation_code")
    readonly_fields = tuple(
        field.name for field in Order._meta.fields
        if field.name not in ("review_reason", "review_note", "settlement_status", "settlement_reference",
                              "cashfree_payment_session_id", "confirmation_code")
    )
    fieldsets = (
        ("Order", {"fields": ("id", "order_day", "daily_order_number", "status", "order_type",
                              "restaurant", "created_at", "accepted_at", "preparing_minutes",
                              "reminder_sent_at", "rejection_reason", "confirmation_attempts")}),
        ("Customer and delivery", {"fields": ("customer", "customer_name", "customer_phone",
            "customer_email", "delivery_partner", "delivery_address", "delivery_latitude",
            "delivery_longitude", "delivery_option", "delivery_time_text", "scheduled_date")}),
        ("Bill and gateway", {"fields": ("item_total", "commission_percentage", "commission_amount",
            "platform_fee", "delivery_fee", "customer_total", "restaurant_payout", "gateway_amount",
            "gateway_payment_status", "paid_at", "cashfree_order_id", "cashfree_payment_id")}),
        ("Refund", {"fields": ("refund_status", "refund_id", "refund_requested_at",
                               "refund_attempts", "refund_error")}),
        ("Team review", {"fields": ("review_reason", "review_note")}),
        ("Restaurant settlement", {"fields": ("settlement_status", "settlement_reference", "settled_at")}),
    )

    @admin.display(description="Order")
    def reference(self, obj):
        return format_html("{} / #{}", str(obj.pk)[:8].upper(), obj.daily_order_number or "-")

    inlines = (OrderItemInline,)

    def save_model(self, request, obj, form, change):
        if obj.settlement_status == Order.SettlementStatus.SETTLED and obj.settled_at is None:
            from django.utils import timezone
            obj.settled_at = timezone.now()
        if obj.settlement_status != Order.SettlementStatus.SETTLED:
            obj.settled_at = None
        obj.save(update_fields=["settlement_status", "settlement_reference", "settled_at", "review_reason", "review_note"])

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

from .models import RewardWallet, RewardSettings, DailyQuiz, Coupon, Redemption


@admin.register(RewardSettings)
class RewardSettingsAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return not RewardSettings.objects.exists() and super().has_add_permission(request)

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        obj.pk = 1
        super().save_model(request, obj, form, change)


@admin.register(DailyQuiz)
class DailyQuizAdmin(admin.ModelAdmin):
    list_display = ("day", "question", "active")
    ordering = ("-day",)


@admin.register(Coupon)
class CouponAdmin(admin.ModelAdmin):
    autocomplete_fields = ("customers",)
    list_display = ("code", "private", "active", "expires", "minimum_order")
    list_filter = ("private", "active")
    search_fields = ("code",)


@admin.register(RewardWallet)
class WalletAdmin(admin.ModelAdmin):
    list_display = ("user", "balance", "code", "referrals", "referral_coins")
    search_fields = ("user__email", "user__account_profile__phone", "code")
    readonly_fields = tuple(f.name for f in RewardWallet._meta.fields if f.name != "balance")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        obj.save(update_fields=["balance"])


from .models import DailyAccess, DailyPlan, DailyReceipt, DailySubscription


@admin.register(DailyAccess)
class DailyAccessAdmin(admin.ModelAdmin):
    raw_id_fields = ("restaurant",)
    list_display = ("restaurant", "enabled", "pincodes")
    list_filter = ("enabled",)


class DailyReadOnly(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(DailyPlan)
class DailyPlanAdmin(admin.ModelAdmin):
    list_display = ("food", "enabled", "fee", "morning", "evening")
    list_select_related = ("food",)


@admin.register(DailySubscription)
class DailySubscriptionAdmin(DailyReadOnly):
    list_display = ("title", "pincode", "state", "slot", "delivered", "days", "next_day", "paused_until")
    list_filter = ("state", "slot")
    exclude = ("code", "session_id")


@admin.register(DailyReceipt)
class DailyReceiptAdmin(DailyReadOnly):
    list_display = ("day", "shop", "item", "goods", "fee", "advance_used", "completed_at")
    list_select_related = ("subscription__plan__food__restaurant",)
    date_hierarchy = "day"
    list_filter = ("subscription__slot", "subscription__plan__food__restaurant")
    actions = ["totals"]

    def shop(self, row):
        return row.subscription.plan.food.restaurant.name

    def item(self, row):
        return row.subscription.title

    @admin.action(description="Total selected Daily sales and delivery fees", permissions=["view"])
    def totals(self, request, queryset):
        from django.db.models import Sum
        summary = queryset.aggregate(goods=Sum("goods"), fees=Sum("fee"))
        self.message_user(request, f"Goods INR {summary['goods']} / Delivery INR {summary['fees']}")


from .models import DailyPayment


@admin.register(DailyPayment)
class DailyPaymentAdmin(DailyReadOnly):
    list_display = ("subscription_id", "payment_id", "amount", "status", "created_at")
    list_filter = ("status",)
    search_fields = ("payment_id", "subscription__gateway_id")


from .models import SupportTicket


@admin.register(SupportTicket)
class SupportTicketAdmin(PagedAdmin):
    list_display = ("id", "subject", "restaurant", "state", "assigned_to", "updated_at")
    list_filter = ("state", "created_at")
    list_select_related = ("restaurant", "assigned_to")
    search_fields = ("subject", "restaurant__name", "=id")
    ordering = ("-updated_at",)
    readonly_fields = ("created_by", "created_at", "updated_at")
    raw_id_fields = ("restaurant", "order", "subscription")

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "assigned_to":
            from django.contrib.auth import get_user_model
            kwargs["queryset"] = get_user_model().objects.filter(
                is_staff=True, is_active=True, is_superuser=False
            ).order_by("username")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        if not change:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)

    def has_delete_permission(self, request, obj=None):
        return False

from .models import WhatsAppPolicy


@admin.register(WhatsAppPolicy)
class WhatsAppPolicyAdmin(admin.ModelAdmin):
    list_display = ("__str__", "enabled", "daily_limit")

    def has_add_permission(self, request):
        return super().has_add_permission(request) and not WhatsAppPolicy.objects.exists()


from .models import AdCampaign, Advertiser


@admin.register(Advertiser)
class AdvertiserAdmin(admin.ModelAdmin):
    list_display = ("name", "locality", "owner", "active", "created")
    search_fields = ("name", "owner__email")
    list_filter = ("active",)
    readonly_fields = ("owner", "name", "phone", "website", "logo", "locality", "latitude", "longitude", "created")

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    has_view_permission = has_change_permission

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AdCampaign)
class CampaignAdmin(admin.ModelAdmin):
    list_display = ("headline", "shop", "advertiser", "premium", "hero", "house", "approved", "paused", "budget", "spent", "payment")
    list_filter = ("house", "approved", "paused")
    fields = ("shop", "advertiser", "headline", "radius", "house", "approved", "paused", "budget", "daily",
              "rate", "spent", "payment", "gateway")
    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    has_view_permission = has_change_permission
    has_add_permission = has_change_permission

    def has_delete_permission(self, request, obj=None):
        return False

    def get_readonly_fields(self, request, obj=None):
        editable = {"approved", "paused"}
        if not obj or obj.house:
            editable.update({"shop", "headline", "radius"})
        return [field for field in self.fields if field not in editable]

    def save_model(self, request, obj, form, change):
        if not change:
            obj.house = True
            super().save_model(request, obj, form, change)
        elif form.changed_data:
            obj.save(update_fields=form.changed_data)


from .models import WebsiteControl, WebsiteEvent
from .views import website_state


class OwnerControls(admin.ModelAdmin):
    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_add_permission(self, request):
        return False


@admin.register(WebsiteControl)
class WebsiteControlAdmin(OwnerControls):
    list_display = ("__str__", "pause_ads", "pause_rewards", "pause_daily", "pause_payment", "pause_whatsapp")
    readonly_fields = ("live_status", "health")
    fields = ("mode", "live_status", "pause_ads", "pause_rewards", "pause_daily", "pause_payment", "pause_whatsapp", "health")

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    @admin.display(description="Current website")
    def live_status(self, obj):
        from types import SimpleNamespace
        state = website_state(SimpleNamespace())
        return state["siteMode"] + " | Paused: " + (", ".join(state["pausedFeatures"]) or "none")

    def save_model(self, request, obj, form, change):
        fields = list(form.changed_data)
        if "mode" in fields:
            obj.health = {}
            fields.append("health")
        if fields:
            obj.save(update_fields=fields)
            WebsiteEvent.objects.create(feature="owner", reason=f"Mode {obj.mode}. Updated " + ", ".join(form.changed_data))


@admin.register(WebsiteEvent)
class WebsiteEventAdmin(OwnerControls):
    list_display = ("created", "feature", "reason")
    list_filter = ("feature",)


from django.core.files.storage import default_storage
from django.db import transaction
from django.utils.html import format_html_join
from . import ad_media
from .models import RamjicartBanner


class BannerForm(forms.ModelForm):
    upload = forms.FileField(required=False, label="Replace photo or video",
        help_text="JPG, PNG or WebP up to 2 MB each, or one H.264 MP4 up to 10 MB and 30 seconds. Leave blank to keep current media.")
    photo2 = forms.FileField(required=False, label="Slider photo 2")
    photo3 = forms.FileField(required=False, label="Slider photo 3")
    photo4 = forms.FileField(required=False, label="Slider photo 4")
    photo5 = forms.FileField(required=False, label="Slider photo 5")
    clear_media = forms.BooleanField(required=False, label="Delete uploads and restore original banner")

    class Meta:
        model = RamjicartBanner
        fields = ("enabled",)

    def clean(self):
        data = super().clean()
        self.prepared = []
        files = [data[k] for k in ("upload", "photo2", "photo3", "photo4", "photo5") if data.get(k)]
        if not files:
            return data
        if data.get("clear_media") or not data.get("upload"):
            raise forms.ValidationError("Use the first upload field and uncheck Delete when replacing media.")
        video = files[0].name.lower().endswith(".mp4")
        kind = "video" if video else "carousel" if len(files) > 1 else "photo"
        try:
            self.prepared = ad_media.prepare(kind, files)
        except (ValueError, OSError) as exc:
            raise forms.ValidationError("Choose 1–5 valid photos or a single H.264 MP4 within the size and duration limits.") from exc
        return data


@admin.register(RamjicartBanner)
class BannerAdmin(OwnerControls):
    form = BannerForm
    list_display = ("position", "enabled", "kind")
    readonly_fields = ("position", "preview")
    fields = ("position", "enabled", "preview", "upload", "photo2", "photo3", "photo4", "photo5", "clear_media")

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    @admin.display(description="Current media")
    def preview(self, obj):
        if not obj.media_files:
            return "Original Ramjicart banner"
        template = ('<video controls muted preload="metadata" width="280" src="{}"></video>'
                    if obj.kind == "video" else '<img width="180" alt="Banner" src="{}">')
        return format_html_join(" ", template, ((default_storage.url(key),) for key in obj.media_files))

    def save_model(self, request, obj, form, change):
        # Serialize edits and retire existing uploads only after a successful commit.
        current = RamjicartBanner.objects.select_for_update().get(pk=obj.pk)
        obj.media_files = current.media_files
        if not form.prepared and not form.cleaned_data.get("clear_media"):
            return super().save_model(request, obj, form, change)
        obj.media_files = []
        try:
            for upload in form.prepared:
                obj.media_files.append(default_storage.save("ramjicart-banners/" + upload.name, upload))
            super().save_model(request, obj, form, change)
        except Exception:
            for key in obj.media_files:
                default_storage.delete(key)
            raise
        for key in current.media_files:
            transaction.on_commit(lambda name=key: default_storage.delete(name), robust=True)
