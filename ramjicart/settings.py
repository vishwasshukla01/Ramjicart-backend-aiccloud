import os
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlparse

import dj_database_url
from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def env_bool(name, default=False):
    return os.environ.get(name, str(default)).strip().lower() in {"1", "true", "yes"}


def env_list(name, default=""):
    return [value.strip() for value in os.environ.get(name, default).split(",") if value.strip()]


SECRET_KEY = os.environ.get("SECRET_KEY") or os.environ.get("DJANGO_SECRET_KEY")
if not SECRET_KEY:
    raise ImproperlyConfigured("SECRET_KEY must be configured in the environment.")

DEBUG = env_bool("DEBUG", env_bool("DJANGO_DEBUG", False))
ALLOWED_HOSTS = env_list("ALLOWED_HOSTS", os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1"))
CORS_ALLOWED_ORIGINS = env_list("CORS_ALLOWED_ORIGINS")
CSRF_TRUSTED_ORIGINS = env_list(
    "CSRF_TRUSTED_ORIGINS", os.environ.get("DJANGO_CSRF_TRUSTED_ORIGINS", "")
)

database_url = os.environ.get("DATABASE") or os.environ.get("DATABASE_URL")
if database_url:
    database_host = urlparse(database_url).hostname
    DATABASES = {
        "default": dj_database_url.parse(
            database_url,
            conn_max_age=600,
            ssl_require=not DEBUG
            and database_host not in {"localhost", "127.0.0.1", "::1"},
        )
    }
elif DEBUG:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }
else:
    raise ImproperlyConfigured("DATABASE must be set when DEBUG is disabled.")

GOOGLE_MAPS_API_KEY = os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()
GOOGLE_MAPS_MAP_ID = os.environ.get("GOOGLE_MAPS_MAP_ID", "").strip()
FIREBASE_AUTH_ENABLED = env_bool("FIREBASE_AUTH_ENABLED")
FIREBASE_WEB_CONFIG = {
    "apiKey": os.environ.get("FIREBASE_API_KEY", "").strip(),
    "authDomain": os.environ.get("FIREBASE_AUTH_DOMAIN", "").strip(),
    "projectId": os.environ.get("FIREBASE_PROJECT_ID", "").strip(),
    "appId": os.environ.get("FIREBASE_APP_ID", "").strip(),
}
FIREBASE_JS_SDK_VERSION = os.environ.get("FIREBASE_JS_SDK_VERSION", "13.1.0").strip()
FIREBASE_SERVICE_ACCOUNT_FILE = os.environ.get(
    "FIREBASE_SERVICE_ACCOUNT_FILE",
    os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", ""),
).strip()
FIREBASE_SERVICE_ACCOUNT_JSON = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
if FIREBASE_AUTH_ENABLED:
    missing_firebase_config = [key for key, value in FIREBASE_WEB_CONFIG.items() if not value]
    if missing_firebase_config:
        raise ImproperlyConfigured("Firebase Authentication web configuration is incomplete.")
    if not FIREBASE_SERVICE_ACCOUNT_FILE and not FIREBASE_SERVICE_ACCOUNT_JSON:
        raise ImproperlyConfigured("Firebase requires service-account JSON or a private file.")
    if FIREBASE_SERVICE_ACCOUNT_FILE and not Path(FIREBASE_SERVICE_ACCOUNT_FILE).is_file():
        raise ImproperlyConfigured("FIREBASE_SERVICE_ACCOUNT_FILE does not exist.")

CUSTOMER_DISCOVERY_RADIUS_KM = float(os.environ.get("CUSTOMER_DISCOVERY_RADIUS_KM", "5"))
if not 0 < CUSTOMER_DISCOVERY_RADIUS_KM <= 200:
    raise ImproperlyConfigured("Customer radius must be positive and at most 200 km.")

DELIVERY_DISPATCH_RADIUS_KM = float(os.environ.get("DELIVERY_DISPATCH_RADIUS_KM", "10"))
if DELIVERY_DISPATCH_RADIUS_KM <= 0:
    raise ImproperlyConfigured("DELIVERY_DISPATCH_RADIUS_KM must be greater than zero.")

MAX_FOOD_IMAGES = int(os.environ.get("MAX_FOOD_IMAGES", "5"))
if MAX_FOOD_IMAGES < 1:
    raise ImproperlyConfigured("MAX_FOOD_IMAGES must be at least one.")

CASHFREE_ENABLED = env_bool("CASHFREE_ENABLED")
CASHFREE_APP_ID = os.environ.get("CASHFREE_APP_ID", "").strip()
CASHFREE_SECRET_KEY = os.environ.get("CASHFREE_SECRET_KEY", "").strip()
CASHFREE_ENVIRONMENT = os.environ.get("CASHFREE_ENVIRONMENT", "sandbox").strip().lower()
CASHFREE_API_VERSION = os.environ.get("CASHFREE_API_VERSION", "2025-01-01").strip()
CASHFREE_RETURN_URL = os.environ.get("CASHFREE_RETURN_URL", "").strip()
CASHFREE_WEBHOOK_URL = os.environ.get("CASHFREE_WEBHOOK_URL", "").strip()
if CASHFREE_ENVIRONMENT not in {"sandbox", "production"}:
    raise ImproperlyConfigured("CASHFREE_ENVIRONMENT must be sandbox or production.")
if CASHFREE_ENABLED and (not CASHFREE_APP_ID or not CASHFREE_SECRET_KEY):
    raise ImproperlyConfigured("Cashfree requires CASHFREE_APP_ID and CASHFREE_SECRET_KEY.")

INSTALLED_APPS = [
    "ramjicart.admin_config.SecureAdminConfig",
    "django_otp",
    "django_otp.plugins.otp_totp",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "corsheaders",
    "rest_framework",
    "rest_framework_simplejwt.token_blacklist",
    "drf_spectacular",
    "axes",
    "orders.apps.OrdersConfig",
    "notifications.apps.NotificationsConfig",
]

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django_otp.middleware.OTPMiddleware",
    "ramjicart.browser.browser_sessions",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "axes.middleware.AxesMiddleware",
]

AUTHENTICATION_BACKENDS = [
    "axes.backends.AxesStandaloneBackend",
    "django.contrib.auth.backends.ModelBackend",
]
AXES_FAILURE_LIMIT = 5
AXES_COOLOFF_TIME = 0.25
AXES_USE_ATTEMPT_EXPIRATION = True
AXES_LOCKOUT_PARAMETERS = ["ip_address"]
AXES_IPWARE_META_PRECEDENCE_ORDER = ["HTTP_X_FORWARDED_FOR", "REMOTE_ADDR"]
AXES_IPWARE_PROXY_ORDER = "left-most"
AXES_HTTP_RESPONSE_CODE = 429
AXES_ENABLE_RETRY_AFTER_HEADER = True
AXES_LOCKOUT_CALLABLE = "ramjicart.security.login_lockout_response"

REST_FRAMEWORK = {
    # Report views handle ?format=csv and ?format=pdf themselves.
    "URL_FORMAT_OVERRIDE": None,
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework_simplejwt.authentication.JWTAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.AllowAny",
    ],
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "EXCEPTION_HANDLER": "orders.api.exception_handler",
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.ScopedRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "login": "5/minute",
        "register": "10/hour",
        "refresh": "30/minute",
        "checkout": "20/minute",
        "cancel": "20/minute",
        "payment": "60/minute",
        "handover": "60/minute",
    },
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=10),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=7),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "AUTH_HEADER_TYPES": ("Bearer",),
    "UPDATE_LAST_LOGIN": True,
}

CORS_ALLOW_CREDENTIALS = True
CORS_URLS_REGEX = r"^/api/.*$"
CORS_ALLOW_HEADERS = [
    "x-turnstile-token",
    "accept",
    "authorization",
    "content-type",
    "origin",
    "user-agent",
    "x-csrftoken",
    "x-requested-with",
]

ROOT_URLCONF = "ramjicart.urls"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    }
]
WSGI_APPLICATION = "ramjicart.wsgi.application"
ASGI_APPLICATION = "ramjicart.asgi.application"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
LANGUAGE_CODE = "en-in"
TIME_ZONE = "Asia/Kolkata"
USE_I18N = True
USE_TZ = True
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]
MEDIA_URL = "/media/"
MEDIA_ROOT = Path(os.environ.get("MEDIA_ROOT", BASE_DIR / "media"))
R2_ENV_NAMES = (
    "R2_ENDPOINT_URL",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_BUCKET_NAME",
    "R2_PUBLIC_BASE_URL",
)
R2_ENABLED = all(os.environ.get(name, "").strip() for name in R2_ENV_NAMES)
if R2_ENABLED:
    INSTALLED_APPS += ["storages"]
    STORAGES = {
        "default": {"BACKEND": "orders.storage.PublicR2Storage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }
    AWS_S3_ENDPOINT_URL = os.environ["R2_ENDPOINT_URL"].strip()
    AWS_S3_REGION_NAME = "auto"
    AWS_S3_SIGNATURE_VERSION = "s3v4"
    AWS_ACCESS_KEY_ID = os.environ["R2_ACCESS_KEY_ID"].strip()
    AWS_SECRET_ACCESS_KEY = os.environ["R2_SECRET_ACCESS_KEY"].strip()
    AWS_STORAGE_BUCKET_NAME = os.environ["R2_BUCKET_NAME"].strip()
    AWS_QUERYSTRING_AUTH = False
    AWS_FILE_OVERWRITE = False
else:
    STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_SSL_REDIRECT = not DEBUG
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
SECURE_HSTS_SECONDS = 31536000 if not DEBUG else 0
SECURE_HSTS_INCLUDE_SUBDOMAINS = not DEBUG
SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin-allow-popups"

SPECTACULAR_SETTINGS = {
    "TITLE": "DeliveryCart API",
    "DESCRIPTION": "DeliveryCart backend API.",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
}

# Optional shared public catalogue cache. Sessions and authentication use their own cache.
CATALOG_REDIS_URL = os.environ.get("CATALOG_REDIS_URL", "")
PAYMENT_HOLD_MINUTES = max(1, int(os.environ.get("PAYMENT_HOLD_MINUTES", "15")))

NOTIFICATIONS_PUSH_ENABLED = env_bool("NOTIFICATIONS_PUSH_ENABLED", False)
FIREBASE_VAPID_PUBLIC_KEY = os.environ.get("FIREBASE_VAPID_PUBLIC_KEY", "").strip()
if NOTIFICATIONS_PUSH_ENABLED:
    FIREBASE_WEB_CONFIG["messagingSenderId"] = os.environ.get("FIREBASE_MESSAGING_SENDER_ID", "").strip()
    if not FIREBASE_VAPID_PUBLIC_KEY or not all(FIREBASE_WEB_CONFIG.values()) or not (
        FIREBASE_SERVICE_ACCOUNT_JSON or FIREBASE_SERVICE_ACCOUNT_FILE
    ):
        raise ImproperlyConfigured("Web push requires Firebase web config, public VAPID key and Admin credentials.")

ADMIN_REQUIRE_OTP = env_bool("ADMIN_REQUIRE_OTP")
PUBLIC_API_DOCS = env_bool("PUBLIC_API_DOCS", DEBUG)
OTP_TOTP_ISSUER = "Ramjicart"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
X_FRAME_OPTIONS = "DENY"
SECURITY_REDIS_URL = os.environ.get("SECURITY_REDIS_URL", "")
if SECURITY_REDIS_URL:
    CACHES = {"default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": SECURITY_REDIS_URL,
        "KEY_PREFIX": "ramjicart-security",
    }}

ADS_CHECKOUT_ENABLED = env_bool("ADS_CHECKOUT_ENABLED", False)
AD_ORDER_RATE_PAISE = int(os.getenv("AD_ORDER_RATE_PAISE", "20"))
if not 1 <= AD_ORDER_RATE_PAISE <= 100:
    raise ValueError("AD_ORDER_RATE_PAISE must be between 1 and 100")
AD_RATE_PAISE = int(os.getenv("AD_RATE_PAISE", "5"))
if not 1 <= AD_RATE_PAISE <= 100:
    raise ValueError("AD_RATE_PAISE must be between 1 and 100")

WA_TOKEN = os.getenv("WA_TOKEN", "").strip()
WA_NUMBER_ID = os.getenv("WA_NUMBER_ID", "").strip()
WA_LANGUAGE = os.getenv("WA_LANGUAGE", "en")
WA_VERSION = os.getenv("WA_VERSION", "v23.0")
WA_LOGIN = bool(WA_TOKEN and WA_NUMBER_ID and env_bool("WA_LOGIN", False))

TURNSTILE_ENABLED = env_bool("TURNSTILE_ENABLED")
TURNSTILE_SITE_KEY = os.environ.get("TURNSTILE_SITE_KEY", "").strip()
TURNSTILE_SECRET_KEY = os.environ.get("TURNSTILE_SECRET_KEY", "").strip()
TURNSTILE_HOSTS = env_list("TURNSTILE_HOSTS", "ramjicart.in,www.ramjicart.in")
if TURNSTILE_ENABLED and not (TURNSTILE_SITE_KEY and TURNSTILE_SECRET_KEY and TURNSTILE_HOSTS):
    raise ImproperlyConfigured("Configure Turnstile keys and hosts before enabling verification.")
