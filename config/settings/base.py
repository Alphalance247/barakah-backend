"""
Base Django settings for Barakah backend.
Shared across local development, staging, and production.
"""
import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent.parent
load_dotenv(BASE_DIR / ".env")

SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "").strip()

DEBUG = False

ALLOWED_HOSTS: list[str] = [
    h.strip()
    for h in os.getenv("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")
    if h.strip()
]

# Application definition
DJANGO_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
]

THIRD_PARTY_APPS = [
    "corsheaders",
]

LOCAL_APPS = [
    "apps.common",
    "apps.accounts",
    "apps.content",
    "apps.feed",
    "apps.interactions",
    "apps.moderation",
    "apps.notifications",
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "apps.common.middleware.ApiOriginCheckMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# Custom User Model
AUTH_USER_MODEL = "accounts.User"

# Security: Argon2id first, PBKDF2 fallback
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
]

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 8},
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]

# Internationalization (RTL & Arabic/English ready)
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

# Static & Uploaded Media files
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Cache Configuration (Shared Redis when REDIS_URL is configured; LocMemCache for local dev only)
REDIS_URL = os.getenv("REDIS_URL", "").strip()

# Web Push Notifications (VAPID keys — generate via `python manage.py generate_vapid_keys`)
VAPID_PUBLIC_KEY = os.getenv("VAPID_PUBLIC_KEY", "").strip()
VAPID_PRIVATE_KEY = os.getenv("VAPID_PRIVATE_KEY", "").strip()
VAPID_SUBJECT = os.getenv("VAPID_SUBJECT", "mailto:support@barakah.app").strip()
if REDIS_URL:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": REDIS_URL,
        }
    }
else:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "barakah-sanctuary-rate-limit-cache",
        }
    }

# Reverse-Proxy IP Trust (disabled by default so client-supplied X-Forwarded-For is never trusted blindly)
TRUST_X_FORWARDED_FOR = os.getenv("TRUST_X_FORWARDED_FOR", "False").lower() in (
    "true",
    "1",
    "yes",
)
TRUSTED_PROXY_COUNT = int(os.getenv("TRUSTED_PROXY_COUNT", "1"))
TRUSTED_PROXY_IPS = [
    ip.strip()
    for ip in os.getenv("TRUSTED_PROXY_IPS", "").split(",")
    if ip.strip()
]

# Concurrent verification / HLS jobs (each may hold a video in memory and run ffmpeg)
BARAKAH_MEDIA_WORKERS = int(os.getenv("BARAKAH_MEDIA_WORKERS", "2"))

# Barakah Domain Constants (3-minute / 180s maximum video duration with auto-trim)
BARAKAH_MAX_CLIP_DURATION_SECONDS = 180
BARAKAH_DEFAULT_DAILY_WATCH_LIMIT = 30
BARAKAH_ALLOWED_DAILY_LIMITS = (30, 50, 75)

# Admin URL path (defaults to "admin/" locally; production.py requires a custom non-default path)
_raw_admin_path = os.getenv("DJANGO_ADMIN_PATH", "admin/").strip().strip("/")
DJANGO_ADMIN_PATH = f"{_raw_admin_path}/" if _raw_admin_path else "admin/"

# Auth / Session Cookie SameSite policy ("Lax" for same-site/custom domain; "None" for cross-site staging e.g. Vercel -> Railway)
_raw_samesite = os.getenv("AUTH_COOKIE_SAMESITE", "Lax").strip().capitalize()
AUTH_COOKIE_SAMESITE = _raw_samesite if _raw_samesite in ("Lax", "Strict", "None") else "Lax"

# CDN Media Delivery Configuration (Cloudflare R2 / S3 / CloudFront / BunnyCDN ready)
BARAKAH_CDN_BASE_URL = os.getenv("BARAKAH_CDN_BASE_URL", "").rstrip("/")
BARAKAH_MEDIA_CACHE_MAX_AGE = 604800  # 7 days edge cache

# Email Configuration (100% Brevo v3 HTTPS API — works locally and on Railway without SMTP ports)
EMAIL_BACKEND = "apps.common.email_backends.BrevoAPIEmailBackend"
BREVO_API_KEY = os.getenv("BREVO_API_KEY", "").strip()
EMAIL_API_TIMEOUT = int(os.getenv("EMAIL_API_TIMEOUT", "15"))
DEFAULT_FROM_EMAIL = os.getenv(
    "DEFAULT_FROM_EMAIL",
    "Barakah Sanctuary <noreply@barakah.app>",
)

# Structured Logging (stdout/stderr ready for container & cloud log aggregators)
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "standard": {
            "format": "[%(asctime)s] %(levelname)s %(name)s: %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "standard",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": os.getenv("DJANGO_LOG_LEVEL", "INFO"),
    },
    "loggers": {
        "django.request": {
            "handlers": ["console"],
            "level": "WARNING",
            "propagate": False,
        },
        "apps": {
            "handlers": ["console"],
            "level": os.getenv("BARAKAH_LOG_LEVEL", "INFO"),
            "propagate": False,
        },
    },
}

# Optional S3 / Cloudflare R2 Object Storage (activated automatically whenever AWS_STORAGE_BUCKET_NAME is set)
AWS_STORAGE_BUCKET_NAME = os.getenv("AWS_STORAGE_BUCKET_NAME", "").strip()
AWS_S3_REGION_NAME = os.getenv("AWS_S3_REGION_NAME", "us-east-1").strip()
AWS_ACCESS_KEY_ID = os.getenv("AWS_ACCESS_KEY_ID", "").strip()
AWS_SECRET_ACCESS_KEY = os.getenv("AWS_SECRET_ACCESS_KEY", "").strip()
AWS_S3_ENDPOINT_URL = os.getenv("AWS_S3_ENDPOINT_URL", "").strip() or None
AWS_S3_CUSTOM_DOMAIN = os.getenv("AWS_S3_CUSTOM_DOMAIN", "").strip() or None
AWS_DEFAULT_ACL = None
# Private S3 buckets need signed URLs (True) until a CloudFront custom domain is configured (False)
_default_qs_auth = "False" if AWS_S3_CUSTOM_DOMAIN else "True"
AWS_QUERYSTRING_AUTH = os.getenv("AWS_QUERYSTRING_AUTH", _default_qs_auth).lower() in (
    "true",
    "1",
    "yes",
)
AWS_S3_OBJECT_PARAMETERS = {
    "CacheControl": "public, max-age=31536000, immutable",
}
BARAKAH_HLS_ENABLED = os.getenv("BARAKAH_HLS_ENABLED", "True").lower() in (
    "true",
    "1",
    "yes",
)

AWS_USE_INSTANCE_ROLE = os.getenv("AWS_USE_INSTANCE_ROLE", "False").lower() in (
    "true",
    "1",
    "yes",
)
S3_STORAGE_ENABLED = bool(
    AWS_STORAGE_BUCKET_NAME
    and (
        (AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY)
        or AWS_USE_INSTANCE_ROLE
    )
)

# Google Gemini Automated Content Verification
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()

# Google OAuth 2.0 ("Continue with Google" Authorization Code + PKCE)
GOOGLE_OAUTH_CLIENT_ID = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "").strip()
GOOGLE_OAUTH_CLIENT_SECRET = os.getenv("GOOGLE_OAUTH_CLIENT_SECRET", "").strip()
GOOGLE_OAUTH_ALLOWED_ORIGINS = [
    origin.strip().rstrip("/")
    for origin in os.getenv(
        "GOOGLE_OAUTH_ALLOWED_ORIGINS",
        "http://localhost:3000,http://127.0.0.1:3000,https://barakah-i.vercel.app",
    ).split(",")
    if origin.strip()
]
GEMINI_MODEL_PRIMARY = os.getenv("GEMINI_MODEL_PRIMARY", "gemini-3.5-flash-lite").strip()
GEMINI_MODEL_ESCALATION = os.getenv("GEMINI_MODEL_ESCALATION", "gemini-3.5-flash").strip()
GEMINI_API_TIER = os.getenv("GEMINI_API_TIER", "free").strip().lower()
ALLOW_FREE_TIER_WITH_REAL_DATA = os.getenv(
    "ALLOW_FREE_TIER_WITH_REAL_DATA", "False"
).lower() in ("true", "1", "yes")
MODERATION_PROMPT_VERSION = os.getenv("MODERATION_PROMPT_VERSION", "v3").strip() or "v3"
# Days an uploader has to appeal a final rejection; the file is kept that long
MODERATION_APPEAL_WINDOW_DAYS = int(os.getenv("MODERATION_APPEAL_WINDOW_DAYS", "14"))
MODERATION_SYNC_MODE = os.getenv("MODERATION_SYNC_MODE", "False").lower() in (
    "true",
    "1",
    "yes",
)

# Private Quarantine Storage (never publicly served; moves to public S3/CloudFront only on APPROVE)
QUARANTINE_ROOT = BASE_DIR / "private_quarantine"
# Production containers have ephemeral disks, so quarantine defaults to S3 there
_quarantine_default = str(
    os.getenv("DJANGO_SETTINGS_MODULE", "").endswith("production") and S3_STORAGE_ENABLED
)
AWS_S3_QUARANTINE_ENABLED = os.getenv("AWS_S3_QUARANTINE_ENABLED", _quarantine_default).lower() in (
    "true",
    "1",
    "yes",
)

if S3_STORAGE_ENABLED:
    from boto3.s3.transfer import TransferConfig as _S3TransferConfig
    from botocore.config import Config as _BotocoreConfig

    # Single-stream sequential 5 MB multipart uploads + generous retries/timeouts prevent
    # S3 `RequestTimeout` idle-socket errors when publishing videos over constrained uplinks.
    _s3_transfer_cfg = _S3TransferConfig(
        multipart_threshold=5 * 1024 * 1024,
        multipart_chunksize=5 * 1024 * 1024,
        max_concurrency=1,
        use_threads=False,
    )
    _s3_client_cfg = _BotocoreConfig(
        connect_timeout=30,
        read_timeout=180,
        retries={"max_attempts": 6, "mode": "standard"},
    )
    _quarantine_storage_cfg = (
        {
            "BACKEND": "storages.backends.s3.S3Storage",
            "OPTIONS": {
                "bucket_name": AWS_STORAGE_BUCKET_NAME,
                "region_name": AWS_S3_REGION_NAME,
                "endpoint_url": AWS_S3_ENDPOINT_URL,
                "custom_domain": None,
                "querystring_auth": True,
                "querystring_expire": 300,
                "default_acl": None,
                "file_overwrite": False,
                "location": "quarantine",
                "transfer_config": _s3_transfer_cfg,
                "client_config": _s3_client_cfg,
            },
        }
        if AWS_S3_QUARANTINE_ENABLED
        else {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
            "OPTIONS": {
                "location": str(QUARANTINE_ROOT),
                "base_url": None,
            },
        }
    )

    STORAGES = {
        "default": {
            "BACKEND": "storages.backends.s3.S3Storage",
            "OPTIONS": {
                "bucket_name": AWS_STORAGE_BUCKET_NAME,
                "region_name": AWS_S3_REGION_NAME,
                "endpoint_url": AWS_S3_ENDPOINT_URL,
                "custom_domain": AWS_S3_CUSTOM_DOMAIN,
                "querystring_auth": AWS_QUERYSTRING_AUTH,
                "default_acl": AWS_DEFAULT_ACL,
                "file_overwrite": False,
                "object_parameters": AWS_S3_OBJECT_PARAMETERS,
                "location": "media",
                "transfer_config": _s3_transfer_cfg,
                "client_config": _s3_client_cfg,
            },
        },
        "quarantine": _quarantine_storage_cfg,
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    }
else:
    STORAGES = {
        "default": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
        },
        "quarantine": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
            "OPTIONS": {
                "location": str(QUARANTINE_ROOT),
                "base_url": None,
            },
        },
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    }
