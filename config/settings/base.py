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
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "corsheaders.middleware.CorsMiddleware",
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

# Barakah Domain Constants (2-minute / 120s maximum video duration with auto-trim)
BARAKAH_MAX_CLIP_DURATION_SECONDS = 120
BARAKAH_DEFAULT_DAILY_WATCH_LIMIT = 20
BARAKAH_ALLOWED_DAILY_LIMITS = (20, 30, 50)

# Admin URL path (defaults to "admin/" locally; production.py requires a custom non-default path)
_raw_admin_path = os.getenv("DJANGO_ADMIN_PATH", "admin/").strip().strip("/")
DJANGO_ADMIN_PATH = f"{_raw_admin_path}/" if _raw_admin_path else "admin/"

# CDN Media Delivery Configuration (Cloudflare R2 / S3 / CloudFront / BunnyCDN ready)
BARAKAH_CDN_BASE_URL = os.getenv("BARAKAH_CDN_BASE_URL", "").rstrip("/")
BARAKAH_MEDIA_CACHE_MAX_AGE = 604800  # 7 days edge cache

# Email Configuration (Console in local dev; overridden to SMTP in production.py)
EMAIL_BACKEND = os.getenv(
    "DJANGO_EMAIL_BACKEND",
    "django.core.mail.backends.console.EmailBackend",
)
DEFAULT_FROM_EMAIL = os.getenv(
    "DEFAULT_FROM_EMAIL",
    "Barakah Sanctuary <noreply@barakah.app>",
)
EMAIL_HOST = os.getenv("EMAIL_HOST", "smtp.gmail.com")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "587"))
EMAIL_USE_TLS = os.getenv("EMAIL_USE_TLS", "True").lower() in ("true", "1", "yes")
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")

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
    "CacheControl": "public, max-age=604800",
}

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

if S3_STORAGE_ENABLED:
    from boto3.s3.transfer import TransferConfig as _S3TransferConfig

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
                # Use 5 MB sequential/low-concurrency multipart uploads so larger videos
                # don't hit S3 RequestTimeout on constrained uplinks.
                "transfer_config": _S3TransferConfig(
                    multipart_threshold=5 * 1024 * 1024,
                    multipart_chunksize=5 * 1024 * 1024,
                    max_concurrency=2,
                ),
            },
        },
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    }
