"""
JWT Token helpers & authentication utilities for Barakah.
Issues signed JWT tokens and resolves the current authenticated user from either
the `Authorization: Bearer <token>` header or `barakah_access_token` HttpOnly cookie.
"""
from datetime import datetime, timedelta, timezone
import jwt
from django.conf import settings
from django.http import HttpRequest
from .models import User

JWT_ALGORITHM = "HS256"
JWT_EXPIRY_DAYS = 14


def create_access_token(user: User) -> str:
    """Generates a signed JWT access token for the given user."""
    now = datetime.now(tz=timezone.utc)
    payload = {
        "sub": str(user.id),
        "email": user.email,
        "username": user.username,
        "role": user.role,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(days=JWT_EXPIRY_DAYS)).timestamp()),
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=JWT_ALGORITHM)


def get_optional_user(request: HttpRequest) -> User | None:
    """Resolves the authenticated User from Bearer header, HttpOnly cookie, client cookie, or Django session."""
    if getattr(request, "user", None) and request.user.is_authenticated:
        return request.user  # type: ignore[return-value]

    token = None
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header.removeprefix("Bearer ").strip()
    elif "barakah_http_token" in request.COOKIES:
        token = request.COOKIES.get("barakah_http_token")
    elif "barakah_client_token" in request.COOKIES:
        token = request.COOKIES.get("barakah_client_token")
    elif "barakah_access_token" in request.COOKIES:
        token = request.COOKIES.get("barakah_access_token")

    if not token:
        return None

    try:
        decoded = jwt.decode(token, settings.SECRET_KEY, algorithms=[JWT_ALGORITHM])
        user_id = decoded.get("sub")
        if not user_id:
            return None
        user = User.objects.filter(id=user_id, is_active=True).first()
        if not user and decoded.get("email"):
            user = User.objects.filter(
                email__iexact=str(decoded.get("email")),
                is_active=True,
            ).first()
        if user:
            setattr(request, "authenticated_barakah_user", user)
        return user
    except (jwt.PyJWTError, ValueError):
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
