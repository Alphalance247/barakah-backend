"""
Local development settings for Barakah backend.
Uses SQLite by default (or PostgreSQL when USE_POSTGRES=True).
"""
import os
import secrets
from .base import *  # noqa: F403, F401

DEBUG = True

# In local dev only, if DJANGO_SECRET_KEY isn't set in .env, persist a machine-local random key
# (gitignored) so no hardcoded secret ever exists in source control.
if not SECRET_KEY:  # noqa: F405
    _dev_key_file = BASE_DIR / ".dev_secret_key"  # noqa: F405
    if _dev_key_file.is_file():
        SECRET_KEY = _dev_key_file.read_text(encoding="utf-8").strip()
    else:
        SECRET_KEY = secrets.token_urlsafe(48)
        _dev_key_file.write_text(SECRET_KEY, encoding="utf-8")

USE_POSTGRES = os.getenv("USE_POSTGRES", "False").lower() in ("true", "1", "yes")

if USE_POSTGRES:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.getenv("POSTGRES_DB", "barakah"),
            "USER": os.getenv("POSTGRES_USER", "postgres"),
            "PASSWORD": os.getenv("POSTGRES_PASSWORD", "postgres"),
            "HOST": os.getenv("POSTGRES_HOST", "localhost"),
            "PORT": os.getenv("POSTGRES_PORT", "5432"),
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",  # noqa: F405
            "OPTIONS": {
                "timeout": 30,
                "transaction_mode": "IMMEDIATE",
                "init_command": (
                    "PRAGMA journal_mode=WAL; "
                    "PRAGMA synchronous=NORMAL; "
                    "PRAGMA busy_timeout=30000;"
                ),
            },
        }
    }

# Allow Next.js frontend dev server (both localhost and 127.0.0.1 on any dev port)
CORS_ALLOW_ALL_ORIGINS = True
CORS_ALLOW_CREDENTIALS = True

CSRF_TRUSTED_ORIGINS = [
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
]
