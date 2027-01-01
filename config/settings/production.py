"""
Hardened production settings for Barakah backend.
Includes reverse-proxy HTTPS headers, CSRF trusted origins, WhiteNoise static files,
S3/R2 object storage, Neon/Railway PostgreSQL (`DATABASE_URL` + SSL), SMTP email delivery,
shared cache, structured logging, and optional Sentry.
"""
import os
from urllib.parse import parse_qs, unquote, urlparse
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

# Railway deployment ergonomics: automatically allow Railway's assigned public domain
# and internal healthcheck host (`healthcheck.railway.app`) without weakening other hosts.
_IS_RAILWAY = bool(
    os.getenv("RAILWAY_ENVIRONMENT")
    or os.getenv("RAILWAY_ENVIRONMENT_NAME")
    or os.getenv("RAILWAY_PUBLIC_DOMAIN")
)
_RAILWAY_PUBLIC_DOMAIN = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()
if _RAILWAY_PUBLIC_DOMAIN and _RAILWAY_PUBLIC_DOMAIN not in ALLOWED_HOSTS:  # noqa: F405
    ALLOWED_HOSTS.append(_RAILWAY_PUBLIC_DOMAIN)  # noqa: F405
if _IS_RAILWAY and "healthcheck.railway.app" not in ALLOWED_HOSTS:  # noqa: F405
    ALLOWED_HOSTS.append("healthcheck.railway.app")  # noqa: F405

# Trust Railway's reverse-proxy X-Forwarded-For by default so rate limiting tracks real client IPs
if _IS_RAILWAY and "TRUST_X_FORWARDED_FOR" not in os.environ:
    TRUST_X_FORWARDED_FOR = True

# Ensure rate-limit & cache counters are shared across all worker processes (never per-process LocMemCache)
if not REDIS_URL:  # noqa: F405
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.db.DatabaseCache",
            "LOCATION": "barakah_rate_limit_cache",
            # The default of 300 entries lets other traffic evict auth counters
            "OPTIONS": {"MAX_ENTRIES": 100_000, "CULL_FREQUENCY": 4},
        }
    }


def _build_production_database() -> dict:
    """
    Configures PostgreSQL from `DATABASE_URL` (recommended for Neon & Railway Postgres)
    or falls back to individual `POSTGRES_*` environment variables.
    Defaults to `CONN_MAX_AGE=0` and `sslmode=require` (for remote hosts) so serverless
    databases like Neon cleanly scale to zero and work with PgBouncer poolers.
    """
    conn_max_age = int(os.getenv("DB_CONN_MAX_AGE", "0"))
    connect_timeout = int(os.getenv("DB_CONNECT_TIMEOUT", "15"))
    ssl_require_env = os.getenv("DB_SSL_REQUIRE")
    database_url = os.getenv("DATABASE_URL", "").strip()

    if database_url:
        parsed = urlparse(database_url)
        if parsed.scheme not in ("postgres", "postgresql", "postgresql+psycopg"):
            raise ImproperlyConfigured(
                f"Unsupported DATABASE_URL scheme '{parsed.scheme}'. Use a PostgreSQL URL."
            )
        host = parsed.hostname or ""
        db_name = unquote((parsed.path or "").lstrip("/"))
        if not host or not db_name:
            raise ImproperlyConfigured(
                "DATABASE_URL must include both a hostname and database name."
            )
        options: dict[str, str | int] = {"connect_timeout": connect_timeout}
        for key, values in parse_qs(parsed.query).items():
            if values:
                options[key] = values[0]

        is_local_host = host in ("localhost", "127.0.0.1", "::1")
        default_ssl = not is_local_host
        ssl_required = (
            ssl_require_env.lower() in ("true", "1", "yes")
            if ssl_require_env is not None
            else default_ssl
        )
        if ssl_required and "sslmode" not in options:
            options["sslmode"] = "require"

        # Prevent psycopg3 DuplicatePreparedStatement errors when using Neon's `-pooler` (PgBouncer) endpoint
        is_pooled_host = "-pooler." in host
        if is_pooled_host:
            options["prepare_threshold"] = None

        db_config: dict = {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": db_name,
            "USER": unquote(parsed.username or ""),
            "PASSWORD": unquote(parsed.password or ""),
            "HOST": host,
            "PORT": str(parsed.port or 5432),
            "CONN_MAX_AGE": conn_max_age,
            "CONN_HEALTH_CHECKS": True,
            "OPTIONS": options,
        }
        if is_pooled_host:
            db_config["DISABLE_SERVER_SIDE_CURSORS"] = True
        return db_config

    pg_db = os.getenv("POSTGRES_DB", "").strip()
    pg_user = os.getenv("POSTGRES_USER", "").strip()
    pg_password = os.getenv("POSTGRES_PASSWORD", "")
    pg_host = os.getenv("POSTGRES_HOST", "").strip()
    pg_port = os.getenv("POSTGRES_PORT", "5432").strip() or "5432"

    if not (pg_db and pg_user and pg_host):
        raise ImproperlyConfigured(
            "Database not configured for production. Set DATABASE_URL (recommended for Neon/Railway) "
            "or POSTGRES_DB, POSTGRES_USER, POSTGRES_PASSWORD, and POSTGRES_HOST."
        )

    options = {"connect_timeout": connect_timeout}
    is_local_host = pg_host in ("localhost", "127.0.0.1", "::1")
    ssl_required = (
        ssl_require_env.lower() in ("true", "1", "yes")
        if ssl_require_env is not None
        else (not is_local_host)
    )
    if ssl_required:
        options["sslmode"] = "require"

    return {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": pg_db,
        "USER": pg_user,
        "PASSWORD": pg_password,
        "HOST": pg_host,
        "PORT": pg_port,
        "CONN_MAX_AGE": conn_max_age,
        "CONN_HEALTH_CHECKS": True,
        "OPTIONS": options,
    }


DATABASES = {"default": _build_production_database()}

# Reverse-Proxy HTTPS Detection (Railway, Render, Fly.io, AWS ALB, Nginx, Cloudflare)
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
USE_X_FORWARDED_HOST = True

# Strict Cookie & Transport Security
# On Railway, the edge proxy already enforces HTTPS on public domains while internal healthchecks
# probe over HTTP, so default SECURE_SSL_REDIRECT to False on Railway and always exempt /api/v1/health.
_default_ssl_redirect = "False" if _IS_RAILWAY else "True"
SECURE_SSL_REDIRECT = os.getenv("SECURE_SSL_REDIRECT", _default_ssl_redirect).lower() in (
    "true",
    "1",
    "yes",
)
SECURE_REDIRECT_EXEMPT = [r"^api/v1/health/?$"]

SESSION_COOKIE_SECURE = True
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = AUTH_COOKIE_SAMESITE  # noqa: F405
CSRF_COOKIE_SECURE = True
CSRF_COOKIE_HTTPONLY = True
CSRF_COOKIE_SAMESITE = AUTH_COOKIE_SAMESITE  # noqa: F405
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

# Production Email (100% Brevo v3 HTTPS API — fail fast on boot if BREVO_API_KEY is missing)
if not BREVO_API_KEY:  # noqa: F405
    raise ImproperlyConfigured(
        "BREVO_API_KEY must be set in production (use a Brevo v3 API key starting with 'xkeysib-')."
    )
EMAIL_BACKEND = "apps.common.email_backends.BrevoAPIEmailBackend"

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
