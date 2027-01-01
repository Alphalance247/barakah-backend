"""
Cache-Backed Atomic Fixed-Window Rate Limiter for Barakah API endpoints.

Security guarantees:
- Does NOT trust client-supplied `X-Forwarded-For` unless `TRUST_X_FORWARDED_FOR=True`
  (and `REMOTE_ADDR` is an explicitly trusted proxy when `TRUSTED_PROXY_IPS` is configured).
- Uses atomic `cache.add` + `cache.incr` (guarded by a process lock for local LocMemCache;
  natively atomic across workers on Redis).
- Supports explicit custom keys (`key_override`) for per-account / per-email rate limiting
  in addition to per-IP / per-user limiting.
"""
import logging
import threading
import time
from functools import wraps
from typing import Callable
from django.conf import settings
from django.core.cache import cache
from django.http import HttpRequest

logger = logging.getLogger(__name__)
_LOCAL_RL_LOCK = threading.Lock()


def get_client_ip(request: HttpRequest) -> str:
    """
    Returns the verified client IP address.
    Ignores spoofable `X-Forwarded-For` headers unless `settings.TRUST_X_FORWARDED_FOR`
    is explicitly enabled behind a trusted reverse proxy.
    """
    remote_addr = (request.META.get("REMOTE_ADDR") or "127.0.0.1").strip()
    trust_xff = bool(getattr(settings, "TRUST_X_FORWARDED_FOR", False))
    if not trust_xff:
        return remote_addr

    trusted_proxies = getattr(settings, "TRUSTED_PROXY_IPS", None)
    if trusted_proxies and remote_addr not in trusted_proxies:
        return remote_addr

    xff = (request.headers.get("X-Forwarded-For") or "").strip()
    if not xff:
        return remote_addr

    # Take the client IP appended right before our trusted proxy hop(s), never blindly index 0.
    hops = [part.strip() for part in xff.split(",") if part.strip()]
    if not hops:
        return remote_addr
    proxy_count = max(1, int(getattr(settings, "TRUSTED_PROXY_COUNT", 1)))
    idx = max(0, len(hops) - proxy_count)
    return hops[idx]


def get_client_identifier(request: HttpRequest) -> str:
    """
    Identifies the caller by authenticated user ID if logged in,
    or by verified client IP address for anonymous callers.
    """
    user = getattr(request, "authenticated_barakah_user", None)
    if user and getattr(user, "id", None):
        return f"user:{user.id}"
    return f"ip:{get_client_ip(request)}"


def _atomic_increment(cache_key: str, timeout: int) -> int:
    """
    Atomically initializes and increments a rate-limit bucket counter.
    Uses `cache.add` + `cache.incr` (atomic on Redis/Memcached) with a local lock
    protecting in-process cache backends.
    """
    with _LOCAL_RL_LOCK:
        cache.add(cache_key, 0, timeout=timeout)
        try:
            count = int(cache.incr(cache_key))
            # The database cache resets the expiry to 5 minutes on every incr
            cache.touch(cache_key, timeout)
            return count
        except ValueError:
            cache.set(cache_key, 1, timeout=timeout)
            return 1


def _cache_key(scope: str, identifier: str, window_seconds: int) -> str:
    return f"barakah_rl:{scope}:{identifier}:{int(time.time()) // window_seconds}"


def refund_rate_limit(scope: str, key: str, window_seconds: int) -> None:
    """Gives back an attempt counted by `enforce_rate_limit`, e.g. after a successful login."""
    try:
        cache_key = _cache_key(scope, key, window_seconds)
        with _LOCAL_RL_LOCK:
            cache.decr(cache_key)
            cache.touch(cache_key, window_seconds + 2)
    except ValueError:
        pass  # the window rolled over
    except Exception:
        logger.warning("Could not refund rate limit %s", scope, exc_info=True)


def check_rate_limit(
    request: HttpRequest,
    scope: str,
    limit: int,
    window_seconds: int = 60,
    key_override: str | None = None,
) -> tuple[bool, int, int]:
    """
    Atomically increments and checks the request counter for `(scope, identifier)` within `window_seconds`.
    Returns `(is_allowed, remaining_requests, retry_after_seconds)`.
    """
    identifier = key_override or get_client_identifier(request)
    now = int(time.time())
    retry_after = max(1, window_seconds - (now % window_seconds))
    cache_key = _cache_key(scope, identifier, window_seconds)

    try:
        new_count = _atomic_increment(cache_key, timeout=window_seconds + 2)
        if new_count > limit:
            return False, 0, retry_after
        remaining = max(0, limit - new_count)
        return True, remaining, 0
    except Exception:
        # Fail-closed on sensitive auth/OTP scopes so cache outages cannot enable brute-force
        if scope.startswith("auth_"):
            return False, 0, retry_after
        return True, limit, 0


def enforce_rate_limit(
    request: HttpRequest,
    scope: str,
    limit: int,
    window_seconds: int = 60,
    key_override: str | None = None,
) -> None:
    """Imperative helper to enforce an extra rate limit (e.g., per-email on OTP endpoints)."""
    from apps.accounts.api import StructuredAPIError

    allowed, _remaining, retry_after = check_rate_limit(
        request,
        scope=scope,
        limit=limit,
        window_seconds=window_seconds,
        key_override=key_override,
    )
    if not allowed:
        raise StructuredAPIError(
            status_code=429,
            code="RATE_LIMIT_EXCEEDED",
            message=(
                f"Too many requests. Please wait {retry_after} seconds before trying again."
            ),
            field_errors={"retry_after_seconds": str(retry_after)},
        )


def rate_limit(scope: str, limit: int = 30, window_seconds: int = 60):
    """
    Decorator for Django Ninja endpoint functions enforcing `limit` requests per `window_seconds`.
    Raises `StructuredAPIError(429, "RATE_LIMIT_EXCEEDED", ...)` when exceeded.
    """

    def decorator(view_func: Callable):
        @wraps(view_func)
        def _wrapped(request: HttpRequest, *args, **kwargs):
            enforce_rate_limit(
                request,
                scope=scope,
                limit=limit,
                window_seconds=window_seconds,
            )
            return view_func(request, *args, **kwargs)

        return _wrapped

    return decorator
