"""
Sliding-Window / Fixed-Window Cache-Backed Rate Limiter for Barakah API endpoints.
Protects authentication, OTP verification, uploads, and social mutation endpoints
against brute-force and spam without requiring an external Redis server in local dev.
"""
import time
from functools import wraps
from typing import Callable
from django.core.cache import cache
from django.http import HttpRequest


def get_client_identifier(request: HttpRequest) -> str:
    """
    Identifies the caller by authenticated user ID if logged in,
    or by client IP address (`X-Forwarded-For` / `REMOTE_ADDR`) for anonymous callers.
    """
    user = getattr(request, "authenticated_barakah_user", None)
    if user and getattr(user, "id", None):
        return f"user:{user.id}"

    xff = request.headers.get("X-Forwarded-For")
    if xff:
        ip = xff.split(",")[0].strip()
    else:
        ip = request.META.get("REMOTE_ADDR", "127.0.0.1")
    return f"ip:{ip}"


def check_rate_limit(
    request: HttpRequest,
    scope: str,
    limit: int,
    window_seconds: int = 60,
) -> tuple[bool, int, int]:
    """
    Checks and increments the request counter for (scope, client_identifier) within `window_seconds`.
    Returns `(is_allowed, remaining_requests, retry_after_seconds)`.
    """
    client_id = get_client_identifier(request)
    now = int(time.time())
    bucket = now // window_seconds
    retry_after = window_seconds - (now % window_seconds)
    cache_key = f"barakah_rl:{scope}:{client_id}:{bucket}"

    try:
        current_count = cache.get(cache_key, 0)
        if current_count >= limit:
            return False, 0, max(1, retry_after)
        cache.set(cache_key, current_count + 1, timeout=window_seconds + 2)
        remaining = max(0, limit - (current_count + 1))
        return True, remaining, 0
    except Exception:
        # Fail-open if cache backend is unavailable
        return True, limit, 0


def rate_limit(scope: str, limit: int = 30, window_seconds: int = 60):
    """
    Decorator for Django Ninja endpoint functions enforcing `limit` requests per `window_seconds`.
    Raises `StructuredAPIError(429, "RATE_LIMIT_EXCEEDED", ...)` when exceeded.
    """

    def decorator(view_func: Callable):
        @wraps(view_func)
        def _wrapped(request: HttpRequest, *args, **kwargs):
            from apps.accounts.api import StructuredAPIError

            allowed, _remaining, retry_after = check_rate_limit(
                request,
                scope=scope,
                limit=limit,
                window_seconds=window_seconds,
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
            return view_func(request, *args, **kwargs)

        return _wrapped

    return decorator
