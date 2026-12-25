"""
Hardened production settings for Barakah backend.
Includes reverse-proxy HTTPS headers, CSRF trusted origins, WhiteNoise static files,
S3/R2 object storage, SMTP email delivery, shared cache, structured logging, and optional Sentry.
"""
import os
from django.core.exceptions import ImproperlyConfigured
from .base import *  # noqa: F403, F401

DEBUG = False

# Refuse to boot production without a strong, explicitly provisioned DJANGO_SECRET_KEY
if (
    not SECRET_KEY  # noqa: F405
    or len(SECRET_KEY) < 32  # noqa: F405
    or SECRET_KEY.startswith("django-insecure-")  # noqa: F405
):
    raise ImproperlyConfigured(
        "DJANGO_SECRET_KEY must be set in production to a random secret of at least 32 characters."
    )

# Refuse to expose Django Admin at the default /admin/ path in production
if DJANGO_ADMIN_PATH.strip("/").lower() in ("", "admin"):  # noqa: F405
    raise ImproperlyConfigured(
        "DJANGO_ADMIN_PATH must be set to a custom, non-default URL path in production (not 'admin/')."
    )

# Ensure rate-limit & cache counters are shared across all worker processes (never per-process LocMemCache)
if not REDIS_URL:  # noqa: F405
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.db.DatabaseCache",
            "LOCATION": "barakah_rate_limit_cache",
        }
    }

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ["POSTGRES_DB"],
        "USER": os.environ["POSTGRES_USER"],
        "PASSWORD": os.environ["POSTGRES_PASSWORD"],
        "HOST": os.environ["POSTGRES_HOST"],
        "PORT": os.getenv("POSTGRES_PORT", "5432"),
        "CONN_MAX_AGE": 60,
    }
}

# Reverse-Proxy HTTPS Detection (Railway, Render, Fly.io, AWS ALB, Nginx, Cloudflare)
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
USE_X_FORWARDED_HOST = True

# Strict Cookie & Transport Security
SECURE_SSL_REDIRECT = os.getenv("SECURE_SSL_REDIRECT", "True").lower() in (
    "true",
    "1",
    "yes",
)
SESSION_COOKIE_SECURE = True
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SECURE = True
CSRF_COOKIE_HTTPONLY = True
SECURE_HSTS_SECONDS = 31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"

CORS_ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv("CORS_ALLOWED_ORIGINS", "").split(",")
    if origin.strip()
]
CORS_ALLOW_CREDENTIALS = True

CSRF_TRUSTED_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "CSRF_TRUSTED_ORIGINS",
        os.getenv("CORS_ALLOWED_ORIGINS", ""),
    ).split(",")
    if origin.strip()
]

# Static Files via WhiteNoise (serves Django Admin CSS/JS cleanly in production)
MIDDLEWARE = [
    MIDDLEWARE[0],  # noqa: F405  SecurityMiddleware
    "whitenoise.middleware.WhiteNoiseMiddleware",
    *MIDDLEWARE[1:],  # noqa: F405
]

_default_storage = (
    STORAGES["default"]  # noqa: F405
    if "STORAGES" in globals()
    else {"BACKEND": "django.core.files.storage.FileSystemStorage"}
)
_quarantine_storage = (
    STORAGES["quarantine"]  # noqa: F405
    if "STORAGES" in globals() and "quarantine" in STORAGES  # noqa: F405
    else {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
        "OPTIONS": {"location": str(QUARANTINE_ROOT), "base_url": None},  # noqa: F405
    }
)
STORAGES = {
    "default": _default_storage,
    "quarantine": _quarantine_storage,
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

# Production Email (SMTP by default — never silently console-only)
EMAIL_BACKEND = os.getenv(
    "DJANGO_EMAIL_BACKEND",
    "django.core.mail.backends.smtp.EmailBackend",
)

# Optional Sentry Error Tracking (activates automatically when SENTRY_DSN is set)
SENTRY_DSN = os.getenv("SENTRY_DSN", "").strip()
if SENTRY_DSN:
    try:
        import sentry_sdk  # type: ignore[import-untyped]
        from sentry_sdk.integrations.django import DjangoIntegration  # type: ignore[import-untyped]

        sentry_sdk.init(
            dsn=SENTRY_DSN,
            integrations=[DjangoIntegration()],
            traces_sample_rate=float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0.1")),
            send_default_pii=False,
        )
    except ImportError:
        pass
