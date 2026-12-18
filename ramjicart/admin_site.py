from django_otp.admin import OTPAdminSite


class VerifiedAdminSite(OTPAdminSite):
    # Keep existing admin reverse() calls and model registrations working.
    def __init__(self):
        super().__init__(name="admin")
