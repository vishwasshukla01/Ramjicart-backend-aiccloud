import uuid
import secrets
import logging
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.core.validators import RegexValidator
from django.db import models
from django.utils import timezone

logger = logging.getLogger(__name__)


def generate_registration_number():
    return f"HC-{timezone.localdate():%Y}-{secrets.token_hex(8).upper()}"


class AccountProfile(models.Model):
    class Role(models.TextChoices):
        CUSTOMER = "customer", "Customer"
        RESTAURANT = "restaurant", "Restaurant"
        DELIVERY_PARTNER = "delivery_partner", "Delivery partner"

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="account_profile"
    )
    verified_mobile = models.CharField(max_length=10, unique=True, null=True, editable=False)
    firebase_uid = models.CharField(
        max_length=128, unique=True, null=True, blank=True, editable=False
    )
    role = models.CharField(max_length=20, choices=Role.choices)
    phone = models.CharField(max_length=30, blank=True)
    # Latest GPS fix from the delivery partner's device; never set by a customer.
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    location_updated_at = models.DateTimeField(null=True, blank=True)
    approved = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.role == self.Role.RESTAURANT and self.approved:
            restaurant = Restaurant.objects.filter(
                owner_id=self.user_id,
                approved=True,
                certificate_issued_at__isnull=True,
            ).first()
            if restaurant:
                restaurant.certificate_issued_at = timezone.now()
                restaurant.save(update_fields=["certificate_issued_at"])

    def __str__(self):
        return f"{self.user.email} ({self.get_role_display()})"


class Restaurant(models.Model):
    ads_cover = models.FileField(upload_to="ads-covers/", blank=True, editable=False)
    owner = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="restaurant",
    )
    name = models.CharField(max_length=160)
    owner_name = models.CharField(max_length=160, blank=True)
    fssai_number = models.CharField(max_length=14, blank=True, validators=[
        RegexValidator(r"\A[0-9]{14}\Z", "Enter exactly 14 digits.")
    ])
    email = models.EmailField(unique=True)
    registration_number = models.CharField(
        max_length=32,
        unique=True,
        blank=True,
        editable=False,
        default=generate_registration_number,
    )
    certificate_issued_at = models.DateTimeField(
        null=True, blank=True, editable=False
    )
    phone = models.CharField(max_length=30, blank=True)
    address = models.TextField(blank=True)
    logo = models.FileField(upload_to="restaurant-logos/", blank=True)
    nearby_landmark = models.CharField(max_length=160, blank=True)
    market = models.CharField(max_length=160, blank=True)
    city = models.CharField(max_length=100, blank=True)
    pincode = models.CharField(max_length=12, blank=True)
    latitude = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(Decimal("-90")),
            MaxValueValidator(Decimal("90")),
        ],
    )
    longitude = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(Decimal("-180")),
            MaxValueValidator(Decimal("180")),
        ],
    )
    approved = models.BooleanField(default=False)
    accepting_orders = models.BooleanField(default=True)
    opening_hours_enabled = models.BooleanField(default=False)
    opens_at = models.TimeField(null=True, blank=True)
    closes_at = models.TimeField(null=True, blank=True)
    rating = models.DecimalField(max_digits=2, decimal_places=1, null=True, blank=True,
                                 validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("5"))])
    delivery_time = models.CharField(max_length=40, default="30–45 min")
    order_notifications = models.BooleanField(default=True)
    order_sound = models.BooleanField(default=True)
    order_mode = models.CharField(
        max_length=8, default="both",
        choices=[("both", "Pickup and delivery"), ("pickup", "Pickup only"), ("delivery", "Delivery only")],
    )
    pickup_commission_percent = models.DecimalField(
        max_digits=5, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        help_text="Restaurant commission (%). Blank uses base rate. Explicit 0 waives the minimum too.",
    )
    pickup_processing_fee = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(0)],
        help_text="Customer fee per order (INR). Replaces the global platform fee. Blank inherits it.",
    )
    delivery_commission_percent = models.DecimalField(
        max_digits=5, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        help_text="Restaurant commission (%). Blank uses base rate. Explicit 0 waives the minimum too.",
    )
    delivery_processing_fee = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(0)],
        help_text="Customer fee per order (INR). Replaces the global platform fee. Blank inherits it.",
    )
    commission_percentage = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text="Commission percentage currently charged to this restaurant.",
    )
    max_commission_percentage = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text="Admin-approved maximum percentage for this restaurant.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if self.approved and self.certificate_issued_at is None and self.owner_id:
            profile_approved = AccountProfile.objects.filter(
                user_id=self.owner_id,
                role=AccountProfile.Role.RESTAURANT,
                approved=True,
            ).exists()
            if profile_approved:
                self.certificate_issued_at = timezone.now()
                update_fields = kwargs.get("update_fields")
                if update_fields is not None:
                    kwargs["update_fields"] = set(update_fields) | {
                        "certificate_issued_at"
                    }
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        logo_field = self.logo
        logo_name = logo_field.name if logo_field else ""
        result = super().delete(*args, **kwargs)
        if logo_name:
            try:
                logo_field.storage.delete(logo_name)
            except Exception:
                logger.exception("Could not delete restaurant logo %s", logo_name)
        return result

    def clean(self):
        errors = {}
        for field in ("pickup_commission_percent", "delivery_commission_percent"):
            rate = getattr(self, field)
            if rate is not None and self.max_commission_percentage is not None and rate > self.max_commission_percentage:
                errors[field] = "Commission cannot exceed the approved maximum."
        if (self.commission_percentage is not None and self.max_commission_percentage is not None
                and self.commission_percentage > self.max_commission_percentage):
            errors["commission_percentage"] = (
                "Commission cannot exceed the approved maximum."
            )
        if (self.latitude is None) != (self.longitude is None):
            errors["longitude"] = "Latitude and longitude must both be provided."
        if self.opening_hours_enabled and (self.opens_at is None or self.closes_at is None):
            errors["opens_at"] = "Set both opening and closing times, or turn scheduled hours off."
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return self.name

    def accepts_orders_now(self, at=None):
        if not self.accepting_orders:
            return False
        if not self.opening_hours_enabled or self.opens_at is None or self.closes_at is None:
            return True
        local_time = timezone.localtime(at or timezone.now()).time()
        if self.opens_at == self.closes_at:
            return True
        if self.opens_at < self.closes_at:
            return self.opens_at <= local_time < self.closes_at
        return local_time >= self.opens_at or local_time < self.closes_at


class Category(models.Model):
    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(max_length=120, unique=True, blank=True)
    icon = models.CharField(max_length=32, blank=True)
    color = models.CharField(max_length=20, default="#fff3e8")
    is_active = models.BooleanField(default=True)
    sort_order = models.PositiveSmallIntegerField(default=0)

    def save(self, *args, **kwargs):
        if not self.slug:
            from django.utils.text import slugify
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class Food(models.Model):
    restaurant = models.ForeignKey(
        Restaurant, on_delete=models.CASCADE, related_name="foods"
    )
    category = models.ForeignKey(
        Category, on_delete=models.SET_NULL, null=True, blank=True, related_name="foods"
    )
    name = models.CharField(max_length=160)
    description = models.TextField(blank=True)
    image = models.URLField(blank=True)
    image_file = models.ImageField(upload_to="food-images/", blank=True)
    client_request_id = models.CharField(max_length=64, null=True, blank=True)
    price = models.DecimalField(
        max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))]
    )
    available = models.BooleanField(default=True)
    archived = models.BooleanField(default=False, editable=False)
    stock_quantity = models.DecimalField(max_digits=9, decimal_places=2, null=True, blank=True)
    quantity_unit = models.CharField(max_length=8, choices=[("piece", "Piece"), ("kg", "Kilogram")], default="piece")
    variants = models.JSONField(default=list, blank=True)
    addons = models.JSONField(default=list, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(archived=False) | models.Q(available=False),
                name="archived_food_unavailable",
            ),
            models.UniqueConstraint(
                fields=["restaurant", "client_request_id"],
                condition=models.Q(client_request_id__isnull=False),
                name="unique_restaurant_food_client_request_id",
            )
        ]

    def delete(self, *args, **kwargs):
        image_fields = [self.image_file] if self.image_file else []
        image_fields.extend(image.image_file for image in self.images.all() if image.image_file)
        result = super().delete(*args, **kwargs)
        deleted_names = set()
        for image_field in image_fields:
            image_name = image_field.name
            if not image_name or image_name in deleted_names:
                continue
            deleted_names.add(image_name)
            try:
                image_field.storage.delete(image_name)
            except Exception:
                logger.exception("Could not delete product image %s", image_name)
        return result

    def __str__(self):
        return f"{self.name} ({self.restaurant.name})"


class FoodImage(models.Model):
    food = models.ForeignKey(Food, on_delete=models.CASCADE, related_name="images")
    image_file = models.ImageField(upload_to="food-images/")
    position = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["position", "id"]

    def delete(self, *args, **kwargs):
        image_field = self.image_file
        image_name = image_field.name if image_field else ""
        result = super().delete(*args, **kwargs)
        if image_name:
            try:
                image_field.storage.delete(image_name)
            except Exception:
                logger.exception("Could not delete product image %s", image_name)
        return result


class PricingSettings(models.Model):
    delivery_fee = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0"))],
        help_text="Customer delivery charge. Update this value whenever your delivery rate changes.",
    )
    delivery_platform_fee = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        default=Decimal("10.00"),
        validators=[MinValueValidator(Decimal("0"))],
        help_text="Customer platform fee charged on delivery orders.",
    )
    pickup_platform_fee = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        default=Decimal("10.00"),
        validators=[MinValueValidator(Decimal("0"))],
        help_text="Customer platform fee charged on pickup orders.",
    )
    minimum_commission = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        default=Decimal("1.00"),
        validators=[MinValueValidator(Decimal("1.00"))],
    )
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        return None

    def __str__(self):
        return "Marketplace pricing"

    @classmethod
    def current(cls):
        settings_row, _ = cls.objects.get_or_create(pk=1)
        return settings_row


class DeliverySpeedOption(models.Model):
    class Code(models.TextChoices):
        FAST = "fast", "Fast"
        SLOW = "slow", "Slow"
        FREE_SLOT = "free_slot", "Free Slot"

    code = models.CharField(max_length=16, choices=Code.choices, unique=True)
    price = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    slot_cutoff = models.TimeField(null=True, blank=True, help_text="Local cutoff for same-day scheduled delivery. Leave blank for flexible timing.")
    time_text = models.CharField(max_length=80, blank=True)
    is_enabled = models.BooleanField(default=False)
    free_above_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.00"))],
    )

    class Meta:
        ordering = ["code"]

    def clean(self):
        errors = {}
        if self.is_enabled and not self.time_text.strip():
            errors["time_text"] = "Enter the customer-facing delivery time."
        if self.code == self.Code.FAST and self.is_enabled and self.price <= 0:
            errors["price"] = "Fast delivery must have a positive price."
        if self.code != self.Code.SLOW and self.free_above_amount is not None:
            errors["free_above_amount"] = (
                "Only Slow delivery can have a free-above amount."
            )
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return self.get_code_display()


class Order(models.Model):
    class OrderType(models.TextChoices):
        PICKUP = "pickup", "Pickup"
        DELIVERY = "delivery", "Delivery"

    class Status(models.TextChoices):
        PLACED = "placed", "New order"
        PAYMENT_PENDING = "payment_pending", "Payment pending"
        PAID = "paid", "Paid"
        ACCEPTED = "accepted", "Accepted"
        PREPARING = "preparing", "Preparing"
        READY_FOR_PICKUP = "ready_for_pickup", "Ready for pickup"
        ASSIGNED = "assigned", "Delivery partner assigned"
        PICKED_UP = "picked_up", "Picked up"
        OUT_FOR_DELIVERY = "out_for_delivery", "Out for delivery"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"
        PAYMENT_FAILED = "payment_failed", "Payment failed"

    class SettlementStatus(models.TextChoices):
        UNSETTLED = "unsettled", "Unsettled"
        SETTLED = "settled", "Settled"
        FAILED = "failed", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    order_day = models.DateField(null=True, blank=True, editable=False)
    daily_order_number = models.PositiveIntegerField(null=True, blank=True, editable=False)
    customer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="food_orders",
    )
    customer_name = models.CharField(max_length=160)
    customer_email = models.EmailField(blank=True)
    customer_phone = models.CharField(max_length=30)
    delivery_address = models.TextField(blank=True)
    delivery_latitude = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(Decimal("-90")),
            MaxValueValidator(Decimal("90")),
        ],
    )
    delivery_longitude = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(Decimal("-180")),
            MaxValueValidator(Decimal("180")),
        ],
    )
    restaurant = models.ForeignKey(
        Restaurant, on_delete=models.PROTECT, related_name="orders"
    )
    delivery_partner = models.ForeignKey(
        AccountProfile,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assigned_orders",
        limit_choices_to={"role": AccountProfile.Role.DELIVERY_PARTNER},
    )
    order_type = models.CharField(max_length=10, choices=OrderType.choices)
    status = models.CharField(
        max_length=24, choices=Status.choices, default=Status.PLACED
    )
    item_total = models.DecimalField(max_digits=10, decimal_places=2)
    commission_percentage = models.DecimalField(max_digits=5, decimal_places=2)
    commission_amount = models.DecimalField(max_digits=10, decimal_places=2)
    delivery_fee = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal("0"))
    delivery_option = models.CharField(
        max_length=16,
        choices=DeliverySpeedOption.Code.choices,
        blank=True,
        default="",
    )
    checkout_key = models.UUIDField(null=True, editable=False)
    checkout_hash = models.CharField(max_length=64, blank=True, editable=False)
    scheduled_date = models.DateField(null=True, blank=True, db_index=True)
    delivery_time_text = models.CharField(max_length=80, blank=True)
    platform_fee = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal("0"))
    customer_total = models.DecimalField(max_digits=10, decimal_places=2)
    restaurant_payout = models.DecimalField(max_digits=10, decimal_places=2)
    settlement_status = models.CharField(
        max_length=12, choices=SettlementStatus.choices, default=SettlementStatus.UNSETTLED
    )
    settled_at = models.DateTimeField(null=True, blank=True)
    review_reason = models.CharField(max_length=20, blank=True, choices=[
        ("no_show", "Customer no-show"), ("delay", "Restaurant delay"),
        ("cash", "Cash mismatch"), ("resolved", "Resolved"),
    ])
    review_note = models.CharField(max_length=500, blank=True)
    payment_checked_at = models.DateTimeField(null=True, editable=False)
    settlement_reference = models.CharField(max_length=120, blank=True)
    gateway_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    gateway_payment_status = models.CharField(max_length=24, default="not_required")
    cashfree_order_id = models.CharField(max_length=45, blank=True, null=True, unique=True)
    cashfree_payment_session_id = models.TextField(blank=True)
    cashfree_payment_id = models.CharField(max_length=80, blank=True)
    confirmation_code = models.CharField(max_length=4, null=True, blank=True)
    confirmation_attempts = models.PositiveSmallIntegerField(default=0)
    rejection_reason = models.CharField(max_length=300, blank=True)
    preparing_minutes = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(240)]
    )
    accepted_at = models.DateTimeField(null=True, blank=True)
    reminder_sent_at = models.DateTimeField(null=True, blank=True)
    refund_status = models.CharField(max_length=16, default="not_required")
    refund_id = models.CharField(max_length=64, blank=True)
    refund_error = models.TextField(blank=True)
    refund_requested_at = models.DateTimeField(null=True, blank=True)
    refund_attempts = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["customer", "-created_at"], name="order_customer_recent"),
            models.Index(fields=["restaurant", "-created_at"], name="order_shop_recent"),
            models.Index(fields=["delivery_partner", "status", "-created_at"], name="order_driver_status"),
            models.Index(fields=["status", "created_at"], name="order_status_time"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["order_day", "daily_order_number"],
                name="unique_daily_order_number",
            ),
            models.UniqueConstraint(
                fields=["customer", "checkout_key"], name="customer_checkout_once",
            )
        ]

    def clean(self):
        if (self.delivery_latitude is None) != (
            self.delivery_longitude is None
        ):
            raise ValidationError(
                {
                    "delivery_longitude": (
                        "Delivery latitude and longitude must both be provided."
                    )
                }
            )

    def __str__(self):
        return f"{self.id} ({self.get_status_display()})"


class OrderItem(models.Model):
    sale_category = models.CharField(max_length=100, blank=True, editable=False)
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items")
    food = models.ForeignKey(Food, on_delete=models.PROTECT)
    food_name = models.CharField(max_length=160)
    variant_name = models.CharField(max_length=80, blank=True)
    variant_id = models.CharField(max_length=80, blank=True)
    addons = models.JSONField(default=list, blank=True)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    quantity = models.DecimalField(max_digits=7, decimal_places=2, validators=[MinValueValidator(Decimal("0.05"))])
    line_total = models.DecimalField(max_digits=10, decimal_places=2)

    def __str__(self):
        return f"{self.quantity} x {self.food_name}"


class DailyOrderSequence(models.Model):
    day = models.DateField(primary_key=True)
    last_number = models.PositiveIntegerField(default=0)

# Rewards retain current state only, plus redemptions attached to orders.
def referral_code():
    return secrets.token_hex(6).upper()


def weekly_rewards():
    return [5, 10, 10, 15, 15, 20, 25]


class RewardSettings(models.Model):
    enabled = models.BooleanField(default=True)
    weekly = models.JSONField(default=weekly_rewards, help_text="Seven daily coin amounts, e.g. [5,10,10,15,15,20,25]")
    quiz_coins = models.PositiveIntegerField(default=5)
    coins_per_block = models.PositiveIntegerField(default=100, validators=[MinValueValidator(1)])
    rupees_per_block = models.PositiveIntegerField(default=5, validators=[MinValueValidator(1)])
    minimum_order = models.PositiveIntegerField(default=199)
    max_blocks = models.PositiveIntegerField(default=1)
    referrals_enabled = models.BooleanField(default=True)
    daily_invites = models.PositiveIntegerField(default=10, help_text="Maximum credited new signups per inviter per day")
    signup_bonus = models.PositiveIntegerField(default=0)
    welcome_bonus = models.PositiveIntegerField(default=0)
    first_quiz_bonus = models.PositiveIntegerField(default=0)
    first_order_bonus = models.PositiveIntegerField(default=0)
    referral_min_order = models.PositiveIntegerField(default=199)
    show_ads = models.BooleanField(default=True)

    class Meta:
        verbose_name_plural = "Reward settings"

    def clean(self):
        if not isinstance(self.weekly, list) or len(self.weekly) != 7 or any(
            type(v) is not int or not 0 <= v <= 100000 for v in self.weekly
        ):
            raise ValidationError({"weekly": "Enter seven non-negative integers up to 100000."})

    def __str__(self):
        return "Ramji Coins and referrals"


class RewardWallet(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    balance = models.PositiveBigIntegerField(default=0)
    code = models.CharField(max_length=12, unique=True, default=referral_code)
    inviter = models.ForeignKey("self", null=True, on_delete=models.SET_NULL)
    invite_day = models.DateField(null=True)
    invites_today = models.PositiveIntegerField(default=0)
    referrals = models.PositiveIntegerField(default=0)
    referral_coins = models.PositiveBigIntegerField(default=0)
    order_done = models.BooleanField(default=False)
    last_check = models.DateField(null=True)
    streak = models.PositiveSmallIntegerField(default=0)
    last_quiz = models.DateField(null=True)
    quiz_correct = models.BooleanField(default=False)

    def __str__(self):
        return str(self.user)


class DailyQuiz(models.Model):
    day = models.DateField(unique=True, default=timezone.localdate)
    question = models.CharField(max_length=240)
    option_a = models.CharField(max_length=90)
    option_b = models.CharField(max_length=90)
    option_c = models.CharField(max_length=90)
    correct = models.CharField(max_length=1, choices=[(x,x) for x in "ABC"])
    active = models.BooleanField(default=True)

    def __str__(self):
        return self.question


class Coupon(models.Model):
    code = models.SlugField(unique=True)
    private = models.BooleanField(default=False, help_text="Only selected customers can see and use private coupons.")
    customers = models.ManyToManyField(AccountProfile, blank=True, limit_choices_to={"role":"customer"})
    active = models.BooleanField(default=True)
    expires = models.DateField(null=True, blank=True)
    minimum_order = models.PositiveIntegerField(default=0)
    free_delivery = models.BooleanField(default=False)
    rupees = models.PositiveIntegerField(default=5, help_text="Ignored for free delivery. One use per customer.")

    def clean(self):
        self.code = (self.code or "").upper()
        if not self.free_delivery and not self.rupees:
            raise ValidationError("Enter an amount or select free delivery.")

    def __str__(self):
        return self.code


class Redemption(models.Model):
    order = models.OneToOneField(Order, on_delete=models.PROTECT)
    coupon = models.ForeignKey(Coupon, null=True, on_delete=models.PROTECT)
    coins = models.PositiveIntegerField(default=0)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    released = models.BooleanField(default=False)



class DailyAccess(models.Model):
    """Only administrators can authorise a shop for self-delivered plans."""
    restaurant = models.OneToOneField(Restaurant, on_delete=models.PROTECT)
    enabled = models.BooleanField(default=False)
    pincodes = models.CharField(max_length=500, help_text="Comma-separated six-digit delivery PIN codes")

    def clean(self):
        import re
        if not re.fullmatch(r"[1-9][0-9]{5}(?:,\s*[1-9][0-9]{5})*", self.pincodes or ""):
            raise ValidationError({"pincodes": "Enter six-digit PIN codes separated by commas."})


class DailyPlan(models.Model):
    food = models.OneToOneField(Food, on_delete=models.PROTECT)
    enabled = models.BooleanField(default=True)
    fee = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    morning = models.BooleanField(default=True)
    evening = models.BooleanField(default=False)


class DailySubscription(models.Model):
    sale_category = models.CharField(max_length=100, blank=True, editable=False)
    customer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    plan = models.ForeignKey(DailyPlan, on_delete=models.PROTECT)
    gateway_id = models.CharField(max_length=45, unique=True, null=True, editable=False)
    session_id = models.TextField(blank=True, editable=False)
    advance = models.DecimalField(max_digits=13, decimal_places=2, default=0)
    terms_accepted_at = models.DateTimeField(null=True, editable=False)
    title = models.CharField(max_length=160)
    price = models.DecimalField(max_digits=10, decimal_places=2)
    fee = models.DecimalField(max_digits=8, decimal_places=2)
    slot = models.CharField(max_length=10)
    address = models.CharField(max_length=300)
    phone = models.CharField(max_length=10)
    pincode = models.CharField(max_length=6)
    days = models.PositiveSmallIntegerField()
    delivered = models.PositiveSmallIntegerField(default=0)
    next_day = models.DateField()
    state = models.CharField(max_length=12, default="active")
    paused_until = models.DateField(null=True)
    extra = models.JSONField(default=dict)
    revision = models.PositiveIntegerField(default=0)
    code = models.CharField(max_length=6, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["plan", "state", "next_day"], name="daily_shop_queue"),
            models.Index(fields=["customer", "state"], name="daily_customer_plans"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["customer", "plan", "slot"],
                condition=models.Q(state__in=["pending", "review", "active", "packing", "out"]), name="daily_one_live_slot"),
        ]


class DailyReceipt(models.Model):
    extra_category = models.CharField(max_length=100, blank=True, editable=False)
    extra_sales = models.DecimalField(max_digits=12, decimal_places=2, default=0, editable=False)
    sale_category = models.CharField(max_length=100, blank=True, editable=False)
    subscription = models.ForeignKey(DailySubscription, on_delete=models.PROTECT)
    day = models.DateField(db_index=True)
    extra = models.JSONField(default=dict)
    advance_used = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    goods = models.DecimalField(max_digits=12, decimal_places=2)
    fee = models.DecimalField(max_digits=8, decimal_places=2)
    completed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["subscription", "day"], name="daily_once_per_day")]


class DailyPayment(models.Model):
    subscription = models.ForeignKey(DailySubscription, on_delete=models.PROTECT)
    payment_id = models.CharField(max_length=100, unique=True)
    amount = models.DecimalField(max_digits=13, decimal_places=2)
    status = models.CharField(max_length=16, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)


class SupportTicket(models.Model):
    class State(models.TextChoices):
        OPEN = "open", "Open"
        WORKING = "working", "In progress"
        ESCALATED = "escalated", "Escalated"
        RESOLVED = "resolved", "Resolved"

    restaurant = models.ForeignKey(Restaurant, on_delete=models.PROTECT)
    order = models.ForeignKey(Order, blank=True, null=True, on_delete=models.PROTECT)
    subscription = models.ForeignKey(DailySubscription, blank=True, null=True, on_delete=models.PROTECT)
    subject = models.CharField(max_length=160)
    description = models.TextField(help_text="Never enter passwords, card details or delivery codes.")
    assigned_to = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                    on_delete=models.SET_NULL, related_name="assigned_cases")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
                                  editable=False, related_name="opened_cases")
    state = models.CharField(max_length=12, choices=State.choices, default=State.OPEN, db_index=True)
    resolution = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "support complaint"
        permissions = [
            ("view_operations", "View company directory and order status"),
            ("view_sales_report", "View and export company sales"),
        ]

    def clean(self):
        if self.order_id and self.order.restaurant_id != self.restaurant_id:
            raise ValidationError({"order": "Choose an order belonging to this shop."})
        if self.subscription_id and self.subscription.plan.food.restaurant_id != self.restaurant_id:
            raise ValidationError({"subscription": "Subscription belongs to a different shop."})
        if self.order_id and self.subscription_id:
            raise ValidationError("Link either a regular order or a Daily subscription.")
        if self.state == self.State.RESOLVED and not self.resolution.strip():
            raise ValidationError({"resolution": "Describe how the complaint was resolved."})

    def __str__(self):
        return f"#{self.pk} {self.subject}"

class WhatsAppPolicy(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    enabled = models.BooleanField(default=False)
    daily_limit = models.PositiveSmallIntegerField(default=6, validators=[MinValueValidator(1), MaxValueValidator(30)])

    def __str__(self):
        return "Customer WhatsApp login"


class PhoneChallenge(models.Model):
    # One row per phone. Never store raw codes or registration tickets.
    key = models.CharField(primary_key=True, max_length=64)
    digest = models.CharField(max_length=64, blank=True)
    sent = models.DateTimeField(null=True, db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    count = models.PositiveSmallIntegerField(default=0)
    verified = models.BooleanField(default=False)


class Advertiser(models.Model):
    ads_cover = models.FileField(upload_to="ads-covers/", blank=True, editable=False)
    owner = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    name = models.CharField(max_length=80)
    phone = models.CharField(max_length=10)
    logo = models.FileField(upload_to="advertiser-logos/", blank=True)
    website = models.URLField(max_length=300, blank=True)
    locality = models.CharField(max_length=100)
    latitude = models.DecimalField(max_digits=9, decimal_places=6)
    longitude = models.DecimalField(max_digits=9, decimal_places=6)
    active = models.BooleanField(default=True)
    created = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name


class AdCampaign(models.Model):
    media_kind = models.CharField(max_length=12, default="legacy", editable=False)
    media_files = models.JSONField(default=list, blank=True, editable=False)
    hero = models.BooleanField(default=False, editable=False)
    premium = models.BooleanField(default=False, editable=False)
    shop = models.ForeignKey(Restaurant, null=True, blank=True, on_delete=models.PROTECT)
    advertiser = models.ForeignKey(Advertiser, null=True, blank=True, on_delete=models.PROTECT)
    headline = models.CharField(max_length=70)
    house = models.BooleanField(default=False, help_text="Free fallback only. Never bills a customer.")
    approved = models.BooleanField(default=False)
    paused = models.BooleanField(default=False)
    radius = models.PositiveSmallIntegerField(default=5, validators=[MinValueValidator(1), MaxValueValidator(20)])
    budget = models.PositiveIntegerField(default=0, help_text="Prepaid budget in paise")
    daily = models.PositiveIntegerField(default=0, help_text="Daily limit in paise")
    rate = models.PositiveSmallIntegerField(default=5, validators=[MinValueValidator(1)])
    spent = models.PositiveIntegerField(default=0)
    day = models.DateField(null=True, blank=True)
    today = models.PositiveIntegerField(default=0)
    gateway = models.CharField(max_length=45, unique=True, null=True, blank=True)
    payment = models.CharField(max_length=80, unique=True, null=True, blank=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.CheckConstraint(
            condition=(models.Q(shop__isnull=False, advertiser__isnull=True) |
                       models.Q(shop__isnull=True, advertiser__isnull=False, house=False)),
            name="one_campaign_owner")]

    def __str__(self):
        return self.headline


class AdView(models.Model):
    campaign = models.ForeignKey(AdCampaign, on_delete=models.PROTECT)
    shop = models.ForeignKey(Restaurant, null=True, blank=True, on_delete=models.PROTECT)
    advertiser = models.ForeignKey(Advertiser, null=True, blank=True, on_delete=models.PROTECT)
    viewer = models.CharField(max_length=64)
    day = models.DateField()
    cost = models.PositiveSmallIntegerField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["viewer", "day", "shop"], name="ad_once_per_shop_day"),
                       models.UniqueConstraint(fields=["viewer", "day", "advertiser"], name="ad_once_per_business_day")]


class WebsiteControl(models.Model):
    """Single owner-controlled policy. Health state is updated under a row lock."""
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    mode = models.CharField(max_length=12, default="normal", choices=[
        ("normal", "Normal"), ("lite", "Lite"), ("emergency", "Emergency - COD only"),
        ("auto", "Automatic recovery"),
    ])
    pause_ads = models.BooleanField(default=False)
    pause_rewards = models.BooleanField(default=False)
    pause_daily = models.BooleanField(default=False, verbose_name="Pause new Daily bookings")
    pause_payment = models.BooleanField(default=False, verbose_name="Pause new online payments")
    pause_whatsapp = models.BooleanField(default=False, verbose_name="Pause new WhatsApp codes")
    health = models.JSONField(default=dict, editable=False)

    class Meta:
        verbose_name_plural = "Website control"

    def __str__(self):
        return "Ramjicart - " + self.get_mode_display()


class WebsiteEvent(models.Model):
    created = models.DateTimeField(auto_now_add=True)
    feature = models.CharField(max_length=32)
    reason = models.CharField(max_length=180)

    class Meta:
        ordering = ["-created"]
        verbose_name_plural = "Website control history"

    def __str__(self):
        return f"{self.feature} - {self.reason}"


class RamjicartBanner(models.Model):
    POSITIONS = (
        ("home0", "Home · Rewards"),
        ("rewards0", "Rewards · Browse shops"),
        ("rewards1", "Rewards · Daily"),
        ("rewards2", "Rewards · Invite friends"),
        ("order0", "Order · Daily"),
        ("order1", "Order · Rewards"),
    )
    position = models.CharField(max_length=16, choices=POSITIONS, unique=True)
    enabled = models.BooleanField(default=True, help_text="OFF hides only the Ramjicart fallback. Paid campaigns still run.")
    media_files = models.JSONField(default=list, editable=False)

    class Meta:
        verbose_name_plural = "Manage Ramjicart Ads"
        ordering = ("position",)

    def __str__(self):
        return self.get_position_display()

    @property
    def kind(self):
        if not self.media_files:
            return "default"
        if len(self.media_files) > 1:
            return "carousel"
        return "video" if self.media_files[0].endswith(".mp4") else "photo"


class SiteVisit(models.Model):
    day = models.DateField()
    browser = models.UUIDField()
    last_seen = models.DateTimeField(db_index=True)
    views = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("day", "browser"), name="one_browser_per_day")]
