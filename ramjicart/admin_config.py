from django.conf import settings
from django.contrib.admin.apps import AdminConfig


class SecureAdminConfig(AdminConfig):
    default_site = ("ramjicart.admin_site.VerifiedAdminSite" if settings.ADMIN_REQUIRE_OTP
                    else "django.contrib.admin.sites.AdminSite")
