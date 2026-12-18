from django.contrib import admin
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
    list_display = ("city", "message", "enabled", "scheduled", "processed")
    readonly_fields = ("processed",)

    def has_change_permission(self, request, obj=None):
        return not (obj and obj.processed) and super().has_change_permission(request, obj)
