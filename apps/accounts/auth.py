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
WS_TICKET_EXPIRY_SECONDS = 60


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


def create_ws_ticket(user: User) -> str:
    """
    Generates a short-lived (60s) WebSocket-only handshake ticket bound to `token_version`.
    Used for cross-site WSS connections (e.g. Vercel -> Railway) without exposing the
    HttpOnly session JWT to JavaScript. Rejected by all REST endpoints.
    """
    now = datetime.now(tz=timezone.utc)
    payload = {
        "sub": str(user.id),
        "purpose": "ws",
        "tv": int(getattr(user, "token_version", 1) or 1),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=WS_TICKET_EXPIRY_SECONDS)).timestamp()),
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

    # Never accept a WebSocket-only ticket as a REST API access token
    if decoded.get("purpose") == "ws":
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


def verify_ws_ticket_stateless(ticket: str) -> str | None:
    """
    Statelessly verifies a short-lived (60s) WebSocket handshake ticket signed by
    `POST /api/v1/auth/ws-ticket` (which already verified `is_active`, `is_email_verified`,
    and `token_version` against the database moments earlier).
    Returns the authenticated `user_id` string, or `None` if invalid/expired.
    """
    if not ticket or ticket.count(".") != 2:
        return None
    try:
        decoded = jwt.decode(
            ticket,
            settings.SECRET_KEY,
            algorithms=[JWT_ALGORITHM],
            leeway=15,
        )
    except (jwt.PyJWTError, ValueError):
        return None

    if decoded.get("purpose") != "ws":
        return None

    user_id = decoded.get("sub")
    return str(user_id) if user_id else None


def decode_user_from_ws_ticket(ticket: str) -> User | None:
    """Decodes a short-lived WebSocket handshake ticket and returns the verified active User."""
    user_id = verify_ws_ticket_stateless(ticket)
    if not user_id:
        return None

    try:
        decoded = jwt.decode(
            ticket,
            settings.SECRET_KEY,
            algorithms=[JWT_ALGORITHM],
            leeway=15,
        )
    except (jwt.PyJWTError, ValueError):
        return None

    user = User.objects.filter(
        id=user_id, is_active=True, is_email_verified=True
    ).first()
    if not user:
        return None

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


def require_authenticated_user(
    request: HttpRequest,
    *,
    allow_unverified: bool = False,
) -> User:
    """
    Strict authentication guard for protected Barakah endpoints.
    Returns the logged-in verified User, raises 401 AUTH_REQUIRED if not signed in,
    or raises 403 EMAIL_NOT_VERIFIED if the account has not verified its email yet.
    """
    from .api import StructuredAPIError

    user = get_optional_user(request)
    if not user:
        raise StructuredAPIError(
            status_code=401,
            code="AUTH_REQUIRED",
            message="Authentication required. Please log in to your Verinoor account to perform this action.",
        )
    if not allow_unverified and not user.is_email_verified:
        raise StructuredAPIError(
            status_code=403,
            code="EMAIL_NOT_VERIFIED",
            message="Please verify your email address before performing this action.",
        )
    return user
