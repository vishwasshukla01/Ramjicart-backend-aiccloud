from django.contrib import admin
from django.db.models import Count
from .models import Campaign, Notice


@admin.register(Notice)
class NoticeAdmin(admin.ModelAdmin):
    list_display = ("message", "kind", "created", "read_at")
    list_filter = ("kind", "created")
    readonly_fields = ("message", "kind", "created", "read_at", "order")

    def get_queryset(self, request):
        return super().get_queryset(request).filter(recipient=request.user)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Campaign)
class CampaignAdmin(admin.ModelAdmin):
    list_display = ("title", "city", "pin", "inactive_days", "weekly", "enabled", "scheduled", "processed", "inbox_count", "clicks")
    readonly_fields = ("processed",)
    actions = ["pause", "resume"]

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(total=Count("notice"), opened=Count("notice__clicked"))

    def inbox_count(self, obj):
        return obj.total

    def clicks(self, obj):
        return obj.opened

    @admin.action(permissions=["change"], description="Pause selected campaigns")
    def pause(self, request, queryset):
        queryset.update(enabled=False)

    @admin.action(permissions=["change"], description="Enable weekly campaigns or send scheduled drafts when due")
    def resume(self, request, queryset):
        from django.db.models import Q
        queryset.filter(Q(weekly=True) | Q(processed=None)).update(enabled=True)

    def has_change_permission(self, request, obj=None):
        return not (obj and obj.processed) and super().has_change_permission(request, obj)
