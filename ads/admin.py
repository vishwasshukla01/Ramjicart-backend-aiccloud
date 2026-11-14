from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from decimal import Decimal
from django.utils.html import format_html

from orders.image_utils import compress_upload
from .forms import AdAdminForm, AdApprovalForm, AdPaymentForm, AdRejectForm
from .money import money
from .models import Ad, AdEvent, AdLike, AdPayment
from .views import _stats


@admin.register(Ad)
class AdAdmin(admin.ModelAdmin):
    form = AdAdminForm
    change_list_template = "admin/ads/change_list.html"
    list_display = ("title", "placement", "status", "start_at", "end_at", "advertiser_name", "manager_actions")
    list_filter = ("status", "placement")
    search_fields = ("title", "advertiser_name", "advertiser_contact")
    readonly_fields = (
        "status", "rate_per_view", "rate_per_click", "rate_per_like", "total_budget",
        "daily_budget_cap", "approved_by", "approved_at", "created_at", "updated_at", "deleted_at",
    )
    fieldsets = (
        ("Creative", {"fields": ("title", "image", "link_url", "placement", "target_pincodes")}),
        ("Schedule and advertiser", {"fields": ("start_at", "end_at", "advertiser_name", "advertiser_contact")}),
        ("Approval and budget", {"fields": ("status", "reject_reason", "rate_per_view", "rate_per_click", "rate_per_like", "total_budget", "daily_budget_cap", "max_views_per_user_per_day", "approved_by", "approved_at")}),
        ("System", {"fields": ("created_at", "updated_at", "deleted_at")}),
    )

    def get_urls(self):
        custom = [
            path("dashboard/", self.admin_site.admin_view(self.dashboard_view), name="ads_dashboard"),
            path("<int:object_id>/approve/", self.admin_site.admin_view(self.approve_view), name="ads_approve"),
            path("<int:object_id>/reject/", self.admin_site.admin_view(self.reject_view), name="ads_reject"),
            path("<int:object_id>/confirm-payment/", self.admin_site.admin_view(self.payment_view), name="ads_payment"),
            path("<int:object_id>/state/<str:action>/", self.admin_site.admin_view(self.state_view), name="ads_state"),
        ]
        return custom + super().get_urls()

    @admin.display(description="Ads Manager")
    def manager_actions(self, obj):
        return format_html(
            '<a class="button" href="{}">Review / approve</a> '
            '<a class="button" href="{}">Reject</a> '
            '<a class="button" href="{}">Confirm payment</a> '
            '<a class="button" href="{}">Pause / resume</a> '
            '<a class="button" href="{}">Dashboard</a>',
            reverse("admin:ads_approve", args=[obj.pk]),
            reverse("admin:ads_reject", args=[obj.pk]),
            reverse("admin:ads_payment", args=[obj.pk]),
            reverse("admin:ads_state", args=[obj.pk, "pause" if obj.status == Ad.Status.ACTIVE else "resume"]),
            reverse("admin:ads_dashboard"),
        )

    def dashboard_view(self, request):
        rows = [_stats(ad) for ad in Ad.objects.filter(deleted_at__isnull=True).order_by("id")]
        total = money(sum((Decimal(row["spent"]) for row in rows), Decimal("0")))
        context = self.admin_site.each_context(request)
        context.update({"title": "Ads Manager dashboard", "rows": rows, "total_earnings": total, "csv_url": "/api/admin/ads/dashboard?format=csv"})
        return TemplateResponse(request, "admin/ads/dashboard.html", context)

    def approve_view(self, request, object_id):
        ad = self.get_queryset(request).filter(pk=object_id, deleted_at__isnull=True).first()
        if not ad:
            self.message_user(request, "Ad not found.", level=messages.ERROR)
            return HttpResponseRedirect(reverse("admin:ads_ad_changelist"))
        form = AdApprovalForm(request.POST or None, initial={
            "rate_per_view": ad.rate_per_view, "rate_per_click": ad.rate_per_click,
            "rate_per_like": ad.rate_per_like, "total_budget": ad.total_budget,
            "daily_budget_cap": ad.daily_budget_cap,
        })
        if request.method == "POST" and form.is_valid():
            if not ad.image:
                form.add_error(None, "Upload an ad image before approval.")
                context = self.admin_site.each_context(request)
                context.update({"title": "Approve ad", "ad": ad, "form": form, "opts": self.model._meta})
                return TemplateResponse(request, "admin/ads/approve.html", context)
            with transaction.atomic():
                ad = Ad.objects.select_for_update().get(pk=ad.pk)
                for field, value in form.cleaned_data.items():
                    setattr(ad, field, money(value) if field in {"rate_per_view", "rate_per_click", "rate_per_like", "total_budget", "daily_budget_cap"} and value is not None else value)
                paid = money(ad.payments.aggregate(total=Sum("amount"))["total"] or 0)
                ad.status = Ad.Status.ACTIVE if paid > 0 else Ad.Status.APPROVED
                ad.approved_by, ad.approved_at, ad.reject_reason = request.user, timezone.now(), ""
                ad.save()
            self.message_user(request, "Ad approved. Active status requires confirmed payment.", level=messages.SUCCESS)
            return HttpResponseRedirect(reverse("admin:ads_ad_changelist"))
        context = self.admin_site.each_context(request)
        context.update({"title": "Approve ad", "ad": ad, "form": form, "opts": self.model._meta})
        return TemplateResponse(request, "admin/ads/approve.html", context)

    def payment_view(self, request, object_id):
        ad = self.get_queryset(request).filter(pk=object_id, deleted_at__isnull=True).first()
        if not ad:
            self.message_user(request, "Ad not found.", level=messages.ERROR)
            return HttpResponseRedirect(reverse("admin:ads_ad_changelist"))
        form = AdPaymentForm(request.POST or None)
        if request.method == "POST" and form.is_valid():
            reference = form.cleaned_data["reference"].strip()
            if AdPayment.objects.filter(ad=ad, reference=reference).exists():
                form.add_error("reference", "This reference is already recorded for this ad.")
                context = self.admin_site.each_context(request)
                context.update({"title": "Confirm ad payment", "ad": ad, "form": form, "opts": self.model._meta})
                return TemplateResponse(request, "admin/ads/payment.html", context)
            with transaction.atomic():
                ad = Ad.objects.select_for_update().get(pk=ad.pk)
                AdPayment.objects.create(
                    ad=ad, amount=money(form.cleaned_data["amount"]),
                    reference=reference, confirmed_by=request.user,
                )
                if ad.approved_at and ad.status == Ad.Status.APPROVED:
                    ad.status = Ad.Status.ACTIVE
                    ad.save(update_fields=["status", "updated_at"])
            self.message_user(request, "Payment recorded and confirmed.", level=messages.SUCCESS)
            return HttpResponseRedirect(reverse("admin:ads_ad_changelist"))
        context = self.admin_site.each_context(request)
        context.update({"title": "Confirm ad payment", "ad": ad, "form": form, "opts": self.model._meta})
        return TemplateResponse(request, "admin/ads/payment.html", context)

    def reject_view(self, request, object_id):
        ad = self.get_queryset(request).filter(pk=object_id, deleted_at__isnull=True).first()
        if not ad:
            self.message_user(request, "Ad not found.", level=messages.ERROR)
            return HttpResponseRedirect(reverse("admin:ads_ad_changelist"))
        form = AdRejectForm(request.POST or None)
        if request.method == "POST" and form.is_valid():
            ad.status = Ad.Status.REJECTED
            ad.reject_reason = form.cleaned_data["reason"].strip()
            ad.save(update_fields=["status", "reject_reason", "updated_at"])
            self.message_user(request, "Ad rejected with reason.", level=messages.SUCCESS)
            return HttpResponseRedirect(reverse("admin:ads_ad_changelist"))
        context = self.admin_site.each_context(request)
        context.update({"title": "Reject ad", "ad": ad, "form": form, "opts": self.model._meta})
        return TemplateResponse(request, "admin/ads/reject.html", context)

    def state_view(self, request, object_id, action):
        ad = self.get_queryset(request).filter(pk=object_id, deleted_at__isnull=True).first()
        if not ad or action not in {"pause", "resume"}:
            self.message_user(request, "Ad or action not found.", level=messages.ERROR)
            return HttpResponseRedirect(reverse("admin:ads_ad_changelist"))
        if request.method == "POST":
            if action == "resume" and ad.status != Ad.Status.PAUSED:
                self.message_user(request, "Only a paused ad can be resumed.", level=messages.ERROR)
                return HttpResponseRedirect(reverse("admin:ads_ad_changelist"))
            with transaction.atomic():
                ad = Ad.objects.select_for_update().get(pk=ad.pk)
                if action == "pause":
                    ad.status = Ad.Status.PAUSED
                else:
                    paid = money(ad.payments.aggregate(total=Sum("amount"))["total"] or 0)
                    ad.status = Ad.Status.ACTIVE if ad.approved_at and paid > 0 else Ad.Status.APPROVED
                ad.save(update_fields=["status", "updated_at"])
            self.message_user(request, f"Ad {action}d.", level=messages.SUCCESS)
            return HttpResponseRedirect(reverse("admin:ads_ad_changelist"))
        context = self.admin_site.each_context(request)
        context.update({"title": f"{action.title()} ad", "ad": ad, "action": action})
        return TemplateResponse(request, "admin/ads/state.html", context)

    def save_model(self, request, obj, form, change):
        if not change:
            obj.status = Ad.Status.PENDING
        uploaded = form.files.get("image")
        if uploaded:
            compressed = compress_upload(uploaded, max_dimension=1280)
            if not compressed:
                raise ValidationError("Upload a valid image.")
            obj.image = compressed
        super().save_model(request, obj, form, change)

    def delete_model(self, request, obj):
        obj.status = Ad.Status.PAUSED
        obj.deleted_at = timezone.now()
        obj.save(update_fields=["status", "deleted_at", "updated_at"])

    def delete_queryset(self, request, queryset):
        queryset.update(status=Ad.Status.PAUSED, deleted_at=timezone.now())


@admin.register(AdPayment)
class AdPaymentAdmin(admin.ModelAdmin):
    list_display = ("ad", "amount", "reference", "confirmed_by", "confirmed_at")
    readonly_fields = ("ad", "amount", "reference", "confirmed_by", "confirmed_at")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AdEvent)
class AdEventAdmin(admin.ModelAdmin):
    list_display = ("ad", "type", "pincode", "amount_charged", "created_at")
    list_filter = ("type", "pincode")
    readonly_fields = tuple(field.name for field in AdEvent._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AdLike)
class AdLikeAdmin(admin.ModelAdmin):
    list_display = ("ad", "identity_key", "active", "updated_at")
    readonly_fields = tuple(field.name for field in AdLike._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
