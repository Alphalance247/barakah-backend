"""
JWT Token helpers & authentication utilities for Barakah.
Issues short-lived, revocable JWTs bound to `User.token_version` and resolves
the authenticated user from Django session, Authorization Bearer header, or
the HttpOnly `barakah_http_token` cookie.
"""
from datetime import datetime, timedelta, timezone
import jwt
from django.conf import settings
from django.http import HttpRequest
from .models import User

JWT_ALGORITHM = "HS256"
DEFAULT_JWT_EXPIRY_HOURS = 72


def get_jwt_expiry_seconds() -> int:
    hours = int(getattr(settings, "BARAKAH_JWT_EXPIRY_HOURS", DEFAULT_JWT_EXPIRY_HOURS))
    return max(3600, hours * 3600)


def create_access_token(user: User) -> str:
    """Generates a signed, revocable JWT access token tied to `user.token_version`."""
    now = datetime.now(tz=timezone.utc)
    expiry_seconds = get_jwt_expiry_seconds()
    payload = {
        "sub": str(user.id),
        "email": user.email,
        "username": user.username,
        "role": user.role,
        "tv": int(getattr(user, "token_version", 1) or 1),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=expiry_seconds)).timestamp()),
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=JWT_ALGORITHM)


def decode_user_from_token(token: str) -> User | None:
    """Decodes a single JWT candidate, verifies `token_version`, and returns the active User."""
    if not token or token.count(".") != 2:
        return None
    try:
        decoded = jwt.decode(token, settings.SECRET_KEY, algorithms=[JWT_ALGORITHM])
    except (jwt.PyJWTError, ValueError):
        return None

    user_id = decoded.get("sub")
    if not user_id:
        return None

    user = User.objects.filter(id=user_id, is_active=True).first()
    if not user:
        return None

    # Enforce instant revocation on logout & password reset
    token_ver = decoded.get("tv")
    current_ver = int(getattr(user, "token_version", 1) or 1)
    if token_ver is None or int(token_ver) != current_ver:
        return None

    return user


def get_optional_user(request: HttpRequest) -> User | None:
    """
    Resolves the authenticated User from Django session, HttpOnly cookie, or Bearer header.
    Tries every available credential candidate in priority order so an invalid or stale
    Bearer header never masks a valid HttpOnly session cookie.
    """
    if getattr(request, "user", None) and request.user.is_authenticated:
        setattr(request, "authenticated_barakah_user", request.user)
        return request.user  # type: ignore[return-value]

    candidates: list[str] = []
    http_cookie = (request.COOKIES.get("barakah_http_token") or "").strip()
    if http_cookie:
        candidates.append(http_cookie)

    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        bearer_token = auth_header.removeprefix("Bearer ").strip()
        if bearer_token and bearer_token not in candidates:
            candidates.append(bearer_token)

    for candidate in candidates:
        user = decode_user_from_token(candidate)
        if user:
            setattr(request, "authenticated_barakah_user", user)
            return user

    return None


def require_authenticated_user(request: HttpRequest) -> User:
    """
    Strict authentication guard for protected Barakah endpoints.
    Returns the logged-in User or raises a 401 AUTH_REQUIRED StructuredAPIError.
    """
    from .api import StructuredAPIError

    user = get_optional_user(request)
    if not user:
        raise StructuredAPIError(
            status_code=401,
            code="AUTH_REQUIRED",
            message="Authentication required. Please log in to your Barakah account to perform this action.",
        )
    return user
