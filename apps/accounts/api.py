"""
Real Database-Backed API endpoints for Authentication, Email Verification,
Password Reset (/api/v1/auth/) and Profiles (/api/v1/profiles/).
All errors raise StructuredAPIError so the frontend receives clear `code`, `message`, and `field_errors`.
"""
from datetime import timedelta
from html import escape as html_escape
import logging
import re
import secrets
from urllib.parse import urlparse
import urllib.request
import uuid
from django.conf import settings
from django.contrib.auth import authenticate, login as django_login, logout as django_logout
from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.storage import default_storage
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Max, Q, Value
from django.db.models.functions import Lower, Replace
from django.http import HttpRequest, HttpResponse
from django.utils import timezone
from ninja import File, Router, UploadedFile
from apps.common.cdn import (
    resolve_cdn_hls_url,
    resolve_cdn_poster_url,
    resolve_cdn_thumbnail_url,
    resolve_cdn_video_url,
    resolve_clip_media_payload,
)
from apps.common.ratelimit import enforce_rate_limit, rate_limit, refund_rate_limit
from apps.common.validators import (
    SAFE_CONTENT_TYPES,
    MAX_AVATAR_FILE_BYTES,
    MAX_AVATAR_URL_LENGTH,
    clean_avatar_url,
    parse_uuid_or_none,
    validate_uploaded_media,
)
from apps.content.media_cleanup import (
    delete_hls_package,
    public_keys_for_clips,
    unreferenced_keys,
)
from apps.content.models import Topic, Clip
from apps.feed.schemas import FeedClipSchema
from apps.interactions.models import (
    ClipLike,
    ClipReshare,
    Comment,
    CommentLike,
    SavedClip,
)
from .known_device import known_device_id, remember_device
from .auth import (
    WS_TICKET_EXPIRY_SECONDS,
    create_access_token,
    create_ws_ticket,
    get_jwt_expiry_seconds,
    get_optional_user,
    require_authenticated_user,
)

logger = logging.getLogger(__name__)

TOPICS_CACHE_KEY = "barakah:onboarding_topics"
TOPICS_CACHE_SECONDS = 300
from .models import (
    User,
    PasswordResetRequest,
    EmailVerificationCode,
    CreatorFollow,
)
from .schemas import (
    SignUpInput,
    LoginInput,
    GoogleAuthInput,
    GoogleConfigOutput,
    ForgotPasswordInput,
    VerifyEmailCodeInput,
    ResendVerificationInput,
    ResetPasswordConfirmInput,
    OnboardingTopicsInput,
    AuthSuccessOutput,
    AuthUserPayload,
    UpdateWatchLimitInput,
    UpdateProfileInput,
    DeleteAccountInput,
    ProfileMediaCardSchema,
    ProfileMediaPageSchema,
    UserProfileOutput,
    CreatorMediaItemSchema,
    PublicCreatorProfileOutput,
    CreatorWatchResponseSchema,
)

auth_router = Router()
profiles_router = Router()

EMAIL_REGEX = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")


class StructuredAPIError(Exception):
    """Custom exception rendered by config.api into `{ status: 'error', code, message, field_errors }`."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        field_errors: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.field_errors = field_errors or {}


def _generate_unique_username(email: str, full_name: str) -> str:
    base = re.sub(r"[^a-z0-9.]+", "", full_name.lower().replace(" ", "."))
    if len(base) < 3:
        base = re.sub(r"[^a-z0-9.]+", "", email.split("@")[0].lower())
    base = base[:24] or "seeker"
    candidate = base
    suffix = 1
    while User.objects.filter(username=candidate).exists():
        candidate = f"{base}.{suffix}"
        suffix += 1
    return candidate


MAX_OTP_ATTEMPTS = 5


def _generate_6_digit_otp() -> str:
    """Generates a cryptographically secure 6-digit OTP using `secrets`."""
    return f"{secrets.randbelow(900000) + 100000:06d}"


def _verify_and_consume_otp(
    user: User,
    purpose: str,
    submitted_code: str,
) -> None:
    """
    Verifies a 6-digit OTP against the user's latest active code with:
    - Atomic DB-backed per-code attempt counter (invalidates code after `MAX_OTP_ATTEMPTS` tries)
    - Constant-time code comparison (`secrets.compare_digest`)
    - Atomic single-use consumption to prevent concurrent race replays
    """
    clean_code = submitted_code.strip()
    if len(clean_code) != 6 or not clean_code.isdigit():
        raise StructuredAPIError(
            status_code=400,
            code="INVALID_CODE_FORMAT",
            message="Please enter a valid 6-digit numeric verification code.",
            field_errors={"code": "Code must be 6 digits."},
        )

    record = (
        EmailVerificationCode.objects.filter(
            user=user,
            purpose=purpose,
            is_used=False,
            expires_at__gt=timezone.now(),
        )
        .order_by("-created_at")
        .first()
    )

    if not record:
        raise StructuredAPIError(
            status_code=400,
            code="INVALID_OR_EXPIRED_CODE",
            message="Invalid or expired 6-digit code. Please request a fresh code.",
            field_errors={"code": "Invalid or expired 6-digit code."},
        )

    # Atomically increment attempt counter in SQL before checking the code
    EmailVerificationCode.objects.filter(id=record.id, is_used=False).update(
        attempts=F("attempts") + 1
    )
    record.refresh_from_db(fields=["attempts", "is_used", "code"])

    if record.is_used or record.attempts > MAX_OTP_ATTEMPTS:
        EmailVerificationCode.objects.filter(id=record.id).update(is_used=True)
        raise StructuredAPIError(
            status_code=400,
            code="CODE_LOCKED",
            message="Too many incorrect attempts. This code has been invalidated — please request a new 6-digit code.",
            field_errors={"code": "Code invalidated after too many attempts."},
        )

    if not secrets.compare_digest(record.code, clean_code):
        if record.attempts >= MAX_OTP_ATTEMPTS:
            EmailVerificationCode.objects.filter(id=record.id).update(is_used=True)
            raise StructuredAPIError(
                status_code=400,
                code="CODE_LOCKED",
                message="Too many incorrect attempts. This code has been invalidated — please request a new 6-digit code.",
                field_errors={"code": "Code invalidated after too many attempts."},
            )
        remaining_attempts = MAX_OTP_ATTEMPTS - record.attempts
        raise StructuredAPIError(
            status_code=400,
            code="INVALID_OR_EXPIRED_CODE",
            message=(
                f"Invalid 6-digit code. {remaining_attempts} "
                f"attempt{'s' if remaining_attempts != 1 else ''} remaining."
            ),
            field_errors={"code": "Invalid 6-digit code."},
        )

    updated = EmailVerificationCode.objects.filter(
        id=record.id,
        is_used=False,
    ).update(is_used=True, updated_at=timezone.now())
    if updated != 1:
        raise StructuredAPIError(
            status_code=400,
            code="INVALID_OR_EXPIRED_CODE",
            message="This 6-digit code has already been used. Please request a new code.",
            field_errors={"code": "Code already used."},
        )


def _issue_verification_code(
    user: User,
    purpose: str = EmailVerificationCode.Purpose.SIGNUP_VERIFY,
) -> str:
    """
    Invalidates previous unused codes for this purpose, generates a fresh 6-digit OTP,
    stores it in the database (visible in Django Admin), and sends the email.
    """
    EmailVerificationCode.objects.filter(
        user=user,
        purpose=purpose,
        is_used=False,
    ).update(is_used=True)

    code = _generate_6_digit_otp()
    EmailVerificationCode.objects.create(
        user=user,
        code=code,
        purpose=purpose,
        expires_at=timezone.now() + timedelta(minutes=30),
    )

    is_signup = purpose == EmailVerificationCode.Purpose.SIGNUP_VERIFY
    subject = (
        "Verify your Barakah Sanctuary email"
        if is_signup
        else "Your Barakah Sanctuary password reset code"
    )
    heading = "Verify your email" if is_signup else "Reset your password"
    intro_line = (
        "Use the 6-digit verification code below to complete your Barakah Sanctuary signup."
        if is_signup
        else "Use the 6-digit code below to reset your Barakah Sanctuary password."
    )
    body = (
        f"Assalamu Alaikum {user.full_name},\n\n"
        f"{intro_line}\n\n"
        f"Your 6-digit Barakah code is: {code}\n\n"
        f"This code is valid for 30 minutes. If you didn't request this, you can safely ignore this email.\n"
        f"May Allah bless your time with knowledge and peace.\n"
        f"— Barakah Sanctuary"
    )
    safe_name = html_escape(user.full_name or "Friend")
    html_body = (
        "<!doctype html>"
        "<html><body style=\"margin:0;padding:24px;background-color:#FAF6EC;"
        "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Inter,sans-serif;color:#1B2A26;\">"
        "<div style=\"max-width:480px;margin:0 auto;background:#FFFFFF;border-radius:16px;"
        "border:1px solid #E3EFE9;padding:32px 28px;\">"
        "<div style=\"font-size:13px;font-weight:700;letter-spacing:0.08em;text-transform:uppercase;"
        "color:#0F5C4D;margin-bottom:8px;\">Barakah Sanctuary</div>"
        f"<h1 style=\"margin:0 0 12px 0;font-size:22px;line-height:1.3;color:#1B2A26;\">{heading}</h1>"
        f"<p style=\"margin:0 0 16px 0;font-size:16px;line-height:1.6;color:#1B2A26;\">Assalamu Alaikum {safe_name},</p>"
        f"<p style=\"margin:0 0 24px 0;font-size:15px;line-height:1.6;color:#5E6B66;\">{intro_line}</p>"
        "<div style=\"background:#E3EFE9;border:1px solid #D4A843;border-radius:12px;"
        "padding:18px;text-align:center;margin:0 0 24px 0;\">"
        f"<span style=\"font-size:32px;font-weight:700;letter-spacing:0.24em;color:#0F5C4D;\">{code}</span>"
        "</div>"
        "<p style=\"margin:0 0 12px 0;font-size:14px;line-height:1.5;color:#5E6B66;\">"
        "This code expires in <strong>30 minutes</strong>. If you didn't request this, you can safely ignore this email."
        "</p>"
        "<p style=\"margin:20px 0 0 0;font-size:14px;color:#5E6B66;\">"
        "May Allah bless your time with knowledge and peace.<br/>"
        "<strong style=\"color:#0F5C4D;\">&mdash; Barakah Sanctuary</strong>"
        "</p>"
        "</div></body></html>"
    )
    try:
        send_mail(
            subject=subject,
            message=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[user.email],
            html_message=html_body,
            fail_silently=False,
        )
    except Exception as exc:
        logger.exception("Failed to send verification email via Brevo to %s", user.email)
        raise StructuredAPIError(
            status_code=503,
            code="EMAIL_DELIVERY_FAILED",
            message="We couldn't send your verification email right now. Please try again shortly.",
        ) from exc
    return code


def _clean_avatar_url(url: str | None) -> str:
    return clean_avatar_url(url)


def _has_completed_onboarding(user: User) -> bool:
    """
    Returns True once the user has chosen their onboarding topics (or has
    `onboarding_completed=True` persisted). Users who clicked 'Skip for now'
    keep `onboarding_completed=False` and empty topics so they are prompted again.
    """
    if user.onboarding_completed:
        return True
    slugs = user.selected_topic_slugs if isinstance(user.selected_topic_slugs, list) else []
    if len(slugs) >= 3:
        user.onboarding_completed = True
        user.save(update_fields=["onboarding_completed"])
        return True
    return False


def _build_auth_payload(user: User) -> AuthUserPayload:
    return AuthUserPayload(
        id=str(user.id),
        username=user.username,
        full_name=user.full_name,
        email=user.email,
        country_code=user.country_code,
        avatar_url=_clean_avatar_url(user.avatar_url),
        bio=user.bio or "",
        badge_title=user.badge_title or "",
        specialty=user.specialty or "Tadabbur",
        institution=user.institution or "",
        is_email_verified=user.is_email_verified,
        is_staff=bool(user.is_staff or user.is_superuser),
        role=user.role,
        onboarding_completed=_has_completed_onboarding(user),
        selected_topic_slugs=list(user.selected_topic_slugs or []),
        daily_watch_limit=user.daily_watch_limit,
        notifications_enabled=bool(getattr(user, "notifications_enabled", False)),
    )


def _get_auth_cookie_samesite() -> str:
    """
    Returns the SameSite policy for `barakah_http_token`.
    Uses `Lax` locally (since `SameSite=None` requires HTTPS `Secure=True`),
    and respects `settings.AUTH_COOKIE_SAMESITE` (`Lax` for custom same-site domains,
    `None` for cross-site deployments like `*.vercel.app` -> `*.up.railway.app`).
    """
    if settings.DEBUG:
        return "Lax"
    value = str(getattr(settings, "AUTH_COOKIE_SAMESITE", "Lax")).strip().capitalize()
    return value if value in ("Lax", "Strict", "None") else "Lax"


def _remember_device(request, response: HttpResponse, user: User) -> None:
    remember_device(request, response, user, samesite=_get_auth_cookie_samesite())


def _clear_auth_cookies(response: HttpResponse) -> None:
    samesite = _get_auth_cookie_samesite()
    response.delete_cookie("barakah_http_token", path="/", samesite=samesite)
    response.delete_cookie("barakah_client_token", path="/")
    response.delete_cookie("barakah_access_token", path="/")


def _set_auth_cookie(response: HttpResponse, token: str) -> None:
    max_age = get_jwt_expiry_seconds()
    samesite = _get_auth_cookie_samesite()
    # Strictly HttpOnly + Secure (in production) auth cookie — JS can never read the JWT
    response.set_cookie(
        key="barakah_http_token",
        value=token,
        max_age=max_age,
        httponly=True,
        secure=not settings.DEBUG,
        samesite=samesite,
        path="/",
    )
    # Remove any legacy JS-readable token cookies
    response.delete_cookie("barakah_client_token", path="/")
    response.delete_cookie("barakah_access_token", path="/")


@auth_router.post("/signup", response=AuthSuccessOutput)
@rate_limit("auth_signup", limit=10, window_seconds=60)
def signup(request, response: HttpResponse, payload: SignUpInput):
    """
    Registers a new Barakah user, validates all fields, generates a 6-digit email verification code,
    and routes them to `/verify-email` before `/onboarding`.
    """
    clean_name = payload.full_name.strip()
    normalized_email = payload.email.lower().strip()
    field_errors: dict[str, str] = {}

    if len(clean_name) < 2 or not any(c.isalpha() for c in clean_name):
        field_errors["full_name"] = "Please enter your full name (at least 2 letters)."

    if not EMAIL_REGEX.match(normalized_email):
        field_errors["email"] = "Please enter a valid email address (e.g. yusuf@example.com)."

    if len(payload.password) < 8:
        field_errors["password"] = "Password must be at least 8 characters long."

    if field_errors:
        raise StructuredAPIError(
            status_code=400,
            code="INVALID_SIGNUP_INPUT",
            message=next(iter(field_errors.values())),
            field_errors=field_errors,
        )

    existing_user = User.objects.filter(email__iexact=normalized_email).first()
    if existing_user:
        if existing_user.is_active and not existing_user.is_email_verified:
            enforce_rate_limit(
                request,
                scope="auth_signup_resend_email",
                limit=5,
                window_seconds=300,
                key_override=f"email:{normalized_email}",
            )
            existing_user.full_name = clean_name
            existing_user.country_code = (
                payload.country.strip() or existing_user.country_code or "US"
            )
            existing_user.set_password(payload.password)
            existing_user.token_version = (
                int(getattr(existing_user, "token_version", 1) or 1) + 1
            )
            existing_user.save(
                update_fields=[
                    "full_name",
                    "country_code",
                    "password",
                    "token_version",
                ]
            )
            _issue_verification_code(
                existing_user,
                purpose=EmailVerificationCode.Purpose.SIGNUP_VERIFY,
            )
            django_login(request, existing_user)
            token = create_access_token(existing_user)
            _set_auth_cookie(response, token)
            return AuthSuccessOutput(
                status="verification_required",
                next_step=f"/verify-email?email={existing_user.email}&resumed=1",
                access_token="",
                user=_build_auth_payload(existing_user),
            )

        raise StructuredAPIError(
            status_code=409,
            code="EMAIL_ALREADY_EXISTS",
            message="An account with this email already exists. Please switch to Log In.",
            field_errors={
                "email": "This email is already registered. Try logging in instead."
            },
        )

    username = _generate_unique_username(normalized_email, clean_name)
    user = User.objects.create_user(
        username=username,
        email=normalized_email,
        password=payload.password,
        full_name=clean_name,
        country_code=payload.country.strip() or "US",
        is_email_verified=False,
        avatar_url="",
        bio="Seeking beneficial Islamic reminders and daily tranquility.",
    )
    # The 6-digit code is emailed and stored in the DB only. It is never returned
    # over the API — retrieve it from Django Admin > Email Verification Codes.
    _issue_verification_code(
        user,
        purpose=EmailVerificationCode.Purpose.SIGNUP_VERIFY,
    )

    django_login(request, user)
    token = create_access_token(user)
    _set_auth_cookie(response, token)

    return AuthSuccessOutput(
        status="created",
        next_step=f"/verify-email?email={normalized_email}",
        access_token="",
        user=_build_auth_payload(user),
    )


@auth_router.post("/verify-email")
@rate_limit("auth_verify_email", limit=12, window_seconds=60)
def verify_email_code(request, response: HttpResponse, payload: VerifyEmailCodeInput):
    """
    Verifies a new user's 6-digit email verification code, marks `is_email_verified = True`,
    and ensures a fresh authenticated HttpOnly session cookie is issued so the user can
    immediately complete topic onboarding without auth errors.
    """
    user = get_optional_user(request)
    if not user and payload.email:
        user = User.objects.filter(email=payload.email.lower().strip()).first()

    if not user:
        raise StructuredAPIError(
            status_code=404,
            code="USER_NOT_FOUND",
            message="Could not locate a user account for that email address.",
            field_errors={"email": "No account found for this email."},
        )

    enforce_rate_limit(
        request,
        scope="auth_verify_email_account",
        limit=10,
        window_seconds=300,
        key_override=f"email:{user.email.lower()}",
    )

    _verify_and_consume_otp(
        user=user,
        purpose=EmailVerificationCode.Purpose.SIGNUP_VERIFY,
        submitted_code=payload.code,
    )

    user.is_email_verified = True
    user.save(update_fields=["is_email_verified"])

    django_login(request, user)
    token = create_access_token(user)
    _set_auth_cookie(response, token)
    _remember_device(request, response, user)

    # Route directly into the feed; topic personalization is shown later as an in-feed pop-up once the user scrolls.
    next_step = "/feed"
    return {
        "status": "verified",
        "is_email_verified": True,
        "next_step": next_step,
        "user": _build_auth_payload(user),
    }


@auth_router.post("/resend-verification")
@rate_limit("auth_resend_verification", limit=6, window_seconds=60)
def resend_verification_code(request, payload: ResendVerificationInput):
    """
    Issues a fresh 6-digit verification code for email verification or password reset.
    Returns a neutral response whether or not the email exists to prevent account enumeration.
    """
    user = get_optional_user(request)
    target_email = (payload.email or "").lower().strip()
    if not user and target_email:
        user = User.objects.filter(email=target_email, is_active=True).first()

    if user:
        _issue_verification_code(user, purpose=payload.purpose)

    return {
        "status": "resent",
        "email": user.email if user else target_email,
        "message": "If an account exists for that email address, a fresh 6-digit code has been sent.",
    }


@auth_router.post("/login", response=AuthSuccessOutput)
@rate_limit("auth_login", limit=12, window_seconds=60)
def login(request, response: HttpResponse, payload: LoginInput):
    """
    Authenticates an existing user with email + password against the Django database.
    Returns a uniform 401 INVALID_CREDENTIALS error to prevent email enumeration.
    """
    normalized_email = payload.email.lower().strip()
    local, _, domain = normalized_email.partition("@")
    account_key = (
        f"{local.replace('.', '')}@{domain}" if domain == "gmail.com" else normalized_email
    )
    existing_user = User.objects.filter(email__iexact=normalized_email).first()
    if not existing_user and domain == "gmail.com":
        existing_user = (
            User.objects.filter(email__iendswith="@gmail.com")
            .annotate(dotless=Replace(Lower("email"), Value("."), Value("")))
            .filter(dotless=account_key.replace(".", ""))
            .first()
        )

    # Failed attempts only. A browser that has signed in to this account before has
    # its own allowance; all other browsers share the account's.
    device_id = known_device_id(request, existing_user) if existing_user else None
    scope, key = (
        ("auth_login_device", f"device:{device_id}")
        if device_id
        else ("auth_login_account", f"email:{account_key}")
    )
    enforce_rate_limit(request, scope=scope, limit=10, window_seconds=900, key_override=key)

    user = (
        authenticate(request, username=existing_user.email, password=payload.password)
        if existing_user
        else None
    )
    if user is None:
        raise StructuredAPIError(
            status_code=401,
            code="INVALID_CREDENTIALS",
            message="Invalid email or password. Please check your credentials and try again.",
        )

    refund_rate_limit(scope, key, window_seconds=900)
    django_login(request, user)
    token = create_access_token(user)
    _set_auth_cookie(response, token)
    _remember_device(request, response, user)

    # Never bypass email verification on login: unverified accounts must verify their 6-digit code first
    if not user.is_email_verified:
        has_active_code = EmailVerificationCode.objects.filter(
            user=user,
            purpose=EmailVerificationCode.Purpose.SIGNUP_VERIFY,
            is_used=False,
            expires_at__gt=timezone.now(),
        ).exists()
        if not has_active_code:
            _issue_verification_code(
                user,
                purpose=EmailVerificationCode.Purpose.SIGNUP_VERIFY,
            )
        next_step = f"/verify-email?email={user.email}"
    else:
        next_step = "/feed"

    return AuthSuccessOutput(
        status="authenticated",
        next_step=next_step,
        access_token="",
        user=_build_auth_payload(user),
    )


def _is_allowed_google_redirect_uri(redirect_uri: str) -> bool:
    """
    Strictly validates the OAuth callback `redirect_uri` against configured frontend origins
    and our exact `/auth/google/callback` route to prevent open-redirect / token-theft attacks.
    """
    clean = (redirect_uri or "").strip()
    if not clean:
        return False
    parsed = urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    if parsed.path.rstrip("/") != "/auth/google/callback":
        return False
    origin = f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
    allowed = {
        o.strip().rstrip("/")
        for o in getattr(settings, "GOOGLE_OAUTH_ALLOWED_ORIGINS", [])
        if o and o.strip()
    }
    for cors_origin in getattr(settings, "CORS_ALLOWED_ORIGINS", []):
        if cors_origin and str(cors_origin).strip():
            allowed.add(str(cors_origin).strip().rstrip("/"))
    if settings.DEBUG:
        allowed.update({"http://localhost:3000", "http://127.0.0.1:3000"})
    return origin in allowed


def _exchange_and_verify_google_code(
    *,
    code: str,
    code_verifier: str,
    redirect_uri: str,
    client_id: str,
    client_secret: str,
) -> dict:
    """
    Exchanges a single-use Google OAuth authorization code (+ PKCE verifier) server-to-server
    with Google's token endpoint and cryptographically verifies the returned OIDC ID token.
    """
    import requests
    from google.auth.transport import requests as google_requests
    from google.oauth2 import id_token as google_id_token

    token_resp = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
            "code_verifier": code_verifier,
        },
        timeout=15,
    )
    if token_resp.status_code != 200:
        logger.warning(
            "Google OAuth token exchange failed (status=%s)", token_resp.status_code
        )
        raise StructuredAPIError(
            status_code=401,
            code="GOOGLE_TOKEN_EXCHANGE_FAILED",
            message="Could not complete Google sign-in. Please try again.",
        )

    token_data = token_resp.json()
    raw_id_token = (token_data.get("id_token") or "").strip()
    if not raw_id_token:
        raise StructuredAPIError(
            status_code=401,
            code="GOOGLE_ID_TOKEN_MISSING",
            message="Google did not return a valid identity token. Please try again.",
        )

    try:
        claims = google_id_token.verify_oauth2_token(
            raw_id_token,
            google_requests.Request(),
            client_id,
            clock_skew_in_seconds=30,
        )
    except Exception as exc:
        logger.warning("Google ID token verification failed: %s", exc)
        raise StructuredAPIError(
            status_code=401,
            code="INVALID_GOOGLE_TOKEN",
            message="Google sign-in verification failed. Please try again.",
        )

    if claims.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
        raise StructuredAPIError(
            status_code=401,
            code="INVALID_GOOGLE_ISSUER",
            message="Invalid Google token issuer.",
        )
    return dict(claims)


@auth_router.get("/google/config", response=GoogleConfigOutput)
def get_google_oauth_config(request):
    """Returns the public Google OAuth Client ID (never the secret) so the frontend stays synced."""
    client_id = getattr(settings, "GOOGLE_OAUTH_CLIENT_ID", "").strip()
    client_secret = getattr(settings, "GOOGLE_OAUTH_CLIENT_SECRET", "").strip()
    enabled = bool(client_id and client_secret)
    return GoogleConfigOutput(
        enabled=enabled,
        client_id=client_id if enabled else "",
    )


@auth_router.post("/google", response=AuthSuccessOutput)
@rate_limit("auth_google", limit=15, window_seconds=60)
def google_oauth_login(request, response: HttpResponse, payload: GoogleAuthInput):
    """
    Completes Google OAuth 2.0 Authorization Code + PKCE sign-in/sign-up.
    Links existing accounts by verified Google `sub` or email, or creates a new verified
    Barakah account and issues the standard HttpOnly session cookie.
    """
    client_id = getattr(settings, "GOOGLE_OAUTH_CLIENT_ID", "").strip()
    client_secret = getattr(settings, "GOOGLE_OAUTH_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        raise StructuredAPIError(
            status_code=503,
            code="GOOGLE_AUTH_NOT_CONFIGURED",
            message="Continue with Google is not configured on this server yet. Please use email sign-in or add GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET.",
        )

    clean_redirect = payload.redirect_uri.strip()
    if not _is_allowed_google_redirect_uri(clean_redirect):
        raise StructuredAPIError(
            status_code=400,
            code="INVALID_REDIRECT_URI",
            message="Invalid Google sign-in callback URL.",
        )

    claims = _exchange_and_verify_google_code(
        code=payload.code.strip(),
        code_verifier=payload.code_verifier.strip(),
        redirect_uri=clean_redirect,
        client_id=client_id,
        client_secret=client_secret,
    )

    google_sub = str(claims.get("sub") or "").strip()
    normalized_email = str(claims.get("email") or "").lower().strip()
    email_verified = bool(claims.get("email_verified"))
    google_name = str(claims.get("name") or "").strip()
    google_picture = clean_avatar_url(str(claims.get("picture") or "").strip())

    if not google_sub or not normalized_email or not email_verified:
        raise StructuredAPIError(
            status_code=400,
            code="GOOGLE_EMAIL_UNVERIFIED",
            message="Your Google account must have a verified email address to sign in to Barakah.",
        )

    user = User.objects.filter(google_sub=google_sub).first()
    if not user:
        user = User.objects.filter(email__iexact=normalized_email).first()

    created = False
    if user:
        if not user.is_active:
            raise StructuredAPIError(
                status_code=403,
                code="ACCOUNT_DISABLED",
                message="This account is currently disabled. Please contact support.",
            )
        update_fields: list[str] = []
        if not user.google_sub:
            user.google_sub = google_sub
            update_fields.append("google_sub")
        if not user.is_email_verified:
            # Whoever registered this address never proved they own it: drop their
            # password and revoke their tokens before the real owner takes over.
            user.set_unusable_password()
            user.token_version = int(user.token_version or 1) + 1
            user.is_email_verified = True
            update_fields.extend(["is_email_verified", "password", "token_version"])
        if not (user.avatar_url or "").strip() and google_picture:
            user.avatar_url = google_picture
            update_fields.append("avatar_url")
        if update_fields:
            user.save(update_fields=update_fields)
    else:
        display_name = google_name or normalized_email.split("@")[0].replace(".", " ").title()
        if len(display_name) < 2:
            display_name = "Barakah Member"
        username = _generate_unique_username(normalized_email, display_name)
        user = User(
            username=username,
            email=normalized_email,
            full_name=display_name[:150],
            country_code=(payload.country or "").strip()[:10] or "NG",
            google_sub=google_sub,
            is_email_verified=True,
            onboarding_completed=False,
            avatar_url=google_picture,
            bio="Seeking beneficial Islamic reminders and daily tranquility.",
        )
        user.set_unusable_password()
        user.save()
        created = True

    django_login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    token = create_access_token(user)
    _set_auth_cookie(response, token)
    _remember_device(request, response, user)

    # Land straight in the feed; topic preferences are gathered via a delayed in-feed sheet after scrolling.
    next_step = "/feed"
    return AuthSuccessOutput(
        status="created" if created else "authenticated",
        next_step=next_step,
        access_token="",
        user=_build_auth_payload(user),
    )


@auth_router.get("/session")
def get_active_session(request):
    """Verifies the current user's session from HttpOnly cookie, Bearer token, or Django session."""
    user = get_optional_user(request)
    if not user:
        return {
            "authenticated": False,
            "user": None,
        }
    return {
        "authenticated": True,
        "user": _build_auth_payload(user),
    }


@auth_router.post("/ws-ticket")
@rate_limit("auth_ws_ticket", limit=60, window_seconds=60)
def issue_websocket_ticket(request):
    """
    Issues a short-lived (60s) WebSocket-only handshake ticket for authenticated,
    verified users so cross-site WSS connections (e.g. Vercel -> Railway) work
    even when browsers block third-party cookies on WebSocket upgrades.
    """
    user = require_authenticated_user(request)
    return {
        "ticket": create_ws_ticket(user),
        "expires_in": WS_TICKET_EXPIRY_SECONDS,
    }


@auth_router.post("/logout")
def logout(request, response: HttpResponse):
    """Revokes all previously issued JWTs via `token_version`, logs out, and clears auth cookies."""
    user = get_optional_user(request)
    if user:
        User.objects.filter(id=user.id).update(token_version=F("token_version") + 1)
    django_logout(request)
    _clear_auth_cookies(response)
    return {"status": "logged_out"}


@auth_router.post("/forgot-password")
@rate_limit("auth_forgot_password", limit=6, window_seconds=60)
def request_password_reset(request, payload: ForgotPasswordInput):
    """
    Generates a 6-digit password reset code if the account exists.
    Always returns a neutral 200 response to prevent email enumeration.
    """
    normalized_email = payload.email.lower().strip()
    user = User.objects.filter(email=normalized_email, is_active=True).first()
    if user:
        otp_code = _issue_verification_code(
            user,
            purpose=EmailVerificationCode.Purpose.PASSWORD_RESET,
        )
        PasswordResetRequest.objects.create(
            user=user,
            reset_token=f"{otp_code}-{secrets.token_hex(8)}",
            expires_at=timezone.now() + timedelta(minutes=30),
        )

    return {
        "status": "sent",
        "email": normalized_email,
        "next_step": f"/reset-password?email={normalized_email}",
        "message": "If an account exists for that email address, a 6-digit password reset code has been sent.",
    }


@auth_router.post("/reset-password")
@rate_limit("auth_reset_password", limit=10, window_seconds=60)
def confirm_password_reset(request, response: HttpResponse, payload: ResetPasswordConfirmInput):
    """
    Verifies the 6-digit reset code for the user's email, sets their new Argon2id password,
    and increments `token_version` so all previously issued JWTs are immediately revoked.
    """
    normalized_email = payload.email.lower().strip()
    enforce_rate_limit(
        request,
        scope="auth_reset_password_account",
        limit=8,
        window_seconds=300,
        key_override=f"email:{normalized_email}",
    )

    user = User.objects.filter(email=normalized_email, is_active=True).first()
    if not user:
        raise StructuredAPIError(
            status_code=400,
            code="INVALID_OR_EXPIRED_CODE",
            message="Invalid or expired 6-digit code. Please request a fresh code.",
            field_errors={"code": "Invalid or expired 6-digit code."},
        )

    _verify_and_consume_otp(
        user=user,
        purpose=EmailVerificationCode.Purpose.PASSWORD_RESET,
        submitted_code=payload.code,
    )

    user.set_password(payload.new_password)
    user.is_email_verified = True
    user.token_version = int(getattr(user, "token_version", 1) or 1) + 1
    user.save(update_fields=["password", "is_email_verified", "token_version"])
    # Lets the owner sign in here even while strangers keep the account limit full
    _remember_device(request, response, user)

    return {
        "status": "password_updated",
        "next_step": "/auth?mode=login",
        "message": "Alhamdulillah, your password has been updated. You may now log in.",
    }


@auth_router.get("/topics")
@rate_limit("topics_read", limit=120, window_seconds=60)
def list_onboarding_topics(request):
    """Returns curated Islamic learning topics with live approved clip counts from the database."""
    cached = cache.get(TOPICS_CACHE_KEY)
    if cached is not None:
        return cached

    topics = list(Topic.objects.all().order_by("created_at"))
    approved_clips = list(
        Clip.objects.filter(verification_status=Clip.VerificationStatus.APPROVED).values(
            "filter_key", "topic_tags"
        )
    )

    def _count_clips_for_topic(slug: str) -> int:
        target = slug.lower()
        aliases = {target}
        if target == "character":
            aliases.add("akhlaq")
        elif target == "akhlaq":
            aliases.add("character")
        total = 0
        for row in approved_clips:
            fk = (row.get("filter_key") or "").strip().lower()
            tags = [
                str(tag).strip().lstrip("#").lower()
                for tag in (row.get("topic_tags") or [])
            ]
            if fk in aliases or any(a in tag for a in aliases for tag in tags):
                total += 1
        return total

    results = []
    for t in topics:
        live_count = _count_clips_for_topic(t.slug)
        clips_label = (
            f"{live_count} clip{'s' if live_count != 1 else ''}"
            if live_count > 0
            else "Explore topic"
        )
        results.append(
            {
                "id": t.slug,
                "title": t.name,
                "clipsLabel": clips_label,
                "clipCount": live_count,
                "icon": t.icon_name,
                "filledIcon": t.slug == "quran",
            }
        )
    payload = {"topics": results}
    cache.set(TOPICS_CACHE_KEY, payload, TOPICS_CACHE_SECONDS)
    return payload


@auth_router.put("/onboarding-topics")
@rate_limit("onboarding_topics", limit=20, window_seconds=60)
def save_onboarding_topics(request, payload: OnboardingTopicsInput):
    """
    Protected Endpoint: Saves the logged-in user's selected topics (>= 3 required)
    into the database and marks onboarding_completed = True.
    """
    user = require_authenticated_user(request)
    if len(payload.topic_slugs) < 3:
        raise StructuredAPIError(
            status_code=400,
            code="MIN_TOPICS_REQUIRED",
            message="Please pick at least 3 topics to personalize your daily finite feed.",
            field_errors={"topic_slugs": "Pick at least 3 topics."},
        )

    user.selected_topic_slugs = payload.topic_slugs
    user.onboarding_completed = True
    user.save(update_fields=["selected_topic_slugs", "onboarding_completed"])

    return {
        "status": "saved",
        "next_step": "/feed",
        "selected_count": len(payload.topic_slugs),
        "topic_slugs": payload.topic_slugs,
        "persisted_for_user": user.email,
        "user": _build_auth_payload(user),
    }


def _format_duration_mmss(seconds: int) -> str:
    mins = max(0, seconds) // 60
    secs = max(0, seconds) % 60
    return f"{mins:02d}:{secs:02d}"


def _format_compact_views(views: int) -> str:
    if views >= 1_000_000:
        return f"{views / 1_000_000:.1f}M"
    if views >= 1_000:
        val = views / 1_000
        return f"{int(val)}k" if val >= 100 else f"{val:.1f}k".replace(".0k", "k")
    return str(views)


PROFILE_MEDIA_PAGE_SIZE = 5

# Creator watch queue: a vertical reel player only ever shows one clip at a
# time, so a window of 12 keeps several swipes buffered ahead while bounding
# how much a prolific creator's profile serializes per request.
CREATOR_WATCH_PAGE_SIZE = 12
CREATOR_WATCH_MAX_PAGE_SIZE = 30
CREATOR_WATCH_FOCUS_LEAD_IN = 2  # clips kept above a deep-linked focus clip

SUBMISSION_STATUSES = [
    Clip.VerificationStatus.PROCESSING,
    Clip.VerificationStatus.PENDING,
    Clip.VerificationStatus.NEEDS_REVIEW,
    Clip.VerificationStatus.AUTO_REJECTED,
    Clip.VerificationStatus.DRAFT,
    Clip.VerificationStatus.REJECTED,
    Clip.VerificationStatus.HIDDEN_PENDING_REVIEW,
    Clip.VerificationStatus.REMOVED,
]


def _serialize_my_profile_tab_page(
    user: User,
    tab: str,
    *,
    offset: int = 0,
    limit: int = PROFILE_MEDIA_PAGE_SIZE,
    request: HttpRequest | None = None,
) -> ProfileMediaPageSchema:
    clean_tab: Literal["lectures", "saved", "submissions"] = (
        tab if tab in ("lectures", "saved", "submissions") else "lectures"
    )
    safe_offset = max(0, int(offset))
    safe_limit = max(1, min(int(limit), 50))

    if clean_tab == "lectures":
        qs = Clip.objects.filter(
            creator=user,
            verification_status=Clip.VerificationStatus.APPROVED,
        ).order_by("-created_at")
        total_count = qs.count()
        batch = list(qs[safe_offset : safe_offset + safe_limit])
        cards = [
            ProfileMediaCardSchema(
                id=str(c.id),
                tab="lectures",
                title=c.title or c.caption[:60],
                image_url=resolve_cdn_thumbnail_url(c.resolved_thumbnail_url, c.resolved_poster_url),
                video_url=resolve_cdn_video_url(c.resolved_video_url, request=request),
                alt=f"{c.title} preview",
                top_badge_label="Verified",
                top_badge_variant="verified",
                duration_or_queue_label=_format_duration_mmss(c.duration_seconds),
                is_pending_card=False,
                views_or_submitted_label=_format_compact_views(c.views_count),
                topic_or_status_tag=(c.category_label or c.filter_key or "Tadabbur").split("•")[0].strip(),
                is_draft_tag=False,
            )
            for c in batch
        ]
    elif clean_tab == "saved":
        # SQL-level distinct saved clip pagination (scales cleanly to 100k+ saved clips)
        # Starts at SavedClip, so Clip's default manager does not filter here:
        # exclude creator-deleted clips explicitly, and keep the count in step
        # with the rows actually returned.
        saved_base = SavedClip.objects.filter(user=user, clip__deleted_at__isnull=True)
        total_count = saved_base.values("clip_id").distinct().count()
        page_rows = list(
            saved_base.values("clip_id")
            .annotate(latest_saved=Max("created_at"))
            .order_by("-latest_saved")[safe_offset : safe_offset + safe_limit]
        )
        page_ids = [r["clip_id"] for r in page_rows]
        clips_by_id = {c.id: c for c in Clip.objects.filter(id__in=page_ids)}
        batch = [clips_by_id[cid] for cid in page_ids if cid in clips_by_id]
        cards = [
            ProfileMediaCardSchema(
                id=str(c.id),
                tab="saved",
                title=c.title or c.caption[:60],
                image_url=resolve_cdn_thumbnail_url(c.resolved_thumbnail_url, c.resolved_poster_url),
                video_url=resolve_cdn_video_url(c.resolved_video_url, request=request),
                alt=f"{c.title} saved preview",
                top_badge_label="Verified",
                top_badge_variant="verified",
                duration_or_queue_label=_format_duration_mmss(c.duration_seconds),
                is_pending_card=False,
                views_or_submitted_label=_format_compact_views(c.views_count),
                topic_or_status_tag=(c.category_label or c.filter_key or "Saved").split("•")[0].strip(),
                is_draft_tag=False,
            )
            for c in batch
        ]
    else:
        qs = Clip.objects.filter(
            creator=user,
            verification_status__in=SUBMISSION_STATUSES,
        ).order_by("-created_at")
        total_count = qs.count()
        batch = list(qs[safe_offset : safe_offset + safe_limit])
        status_chip_map = {
            Clip.VerificationStatus.PROCESSING: "Checking",
            Clip.VerificationStatus.PENDING: "Under review",
            Clip.VerificationStatus.NEEDS_REVIEW: "Under review",
            Clip.VerificationStatus.AUTO_REJECTED: "Possible problem",
            Clip.VerificationStatus.REJECTED: "Not approved",
            Clip.VerificationStatus.HIDDEN_PENDING_REVIEW: "Under review",
            Clip.VerificationStatus.REMOVED: "Removed",
            Clip.VerificationStatus.DRAFT: "Needs attention",
        }
        cards = [
            ProfileMediaCardSchema(
                id=str(pc.id),
                tab="submissions",
                title=pc.title or pc.caption[:60],
                image_url=resolve_cdn_thumbnail_url(pc.resolved_thumbnail_url, pc.resolved_poster_url),
                video_url=resolve_cdn_video_url(pc.resolved_video_url, request=request),
                alt=pc.title,
                top_badge_label=status_chip_map.get(
                    pc.verification_status, pc.verification_status.title()
                ),
                top_badge_variant="admonition",
                duration_or_queue_label=status_chip_map.get(
                    pc.verification_status, pc.verification_status.title()
                ),
                is_pending_card=True,
                views_or_submitted_label=(
                    "Checking your upload…"
                    if pc.verification_status == Clip.VerificationStatus.PROCESSING
                    else (
                        "Team checking (not final)"
                        if pc.verification_status == Clip.VerificationStatus.AUTO_REJECTED
                        else (
                            "Tap to see reason & fix"
                            if pc.verification_status in (Clip.VerificationStatus.REJECTED, Clip.VerificationStatus.REMOVED)
                            else "Under review"
                        )
                    )
                ),
                topic_or_status_tag=status_chip_map.get(
                    pc.verification_status, pc.verification_status.title()
                ),
                is_draft_tag=True,
                verification_status=pc.verification_status,
                rejection_code=pc.rejection_code or "",
                rejection_final=bool(pc.rejection_final),
            )
            for pc in batch
        ]

    next_offset = safe_offset + len(cards)
    has_more = next_offset < total_count
    return ProfileMediaPageSchema(
        tab=clean_tab,
        items=cards,
        offset=safe_offset,
        limit=safe_limit,
        total_count=total_count,
        has_more=has_more,
        next_offset=next_offset if has_more else None,
    )


def _serialize_user_profile(
    user: User,
    request: HttpRequest | None = None,
) -> UserProfileOutput:
    from apps.feed.api import get_or_create_fajr_watch_session

    watch_session = get_or_create_fajr_watch_session(user)
    watched_today = int(watch_session.watched_count)
    remaining_today = max(0, watch_session.effective_limit - watched_today)

    lectures_page = _serialize_my_profile_tab_page(
        user, "lectures", offset=0, limit=PROFILE_MEDIA_PAGE_SIZE, request=request
    )
    saved_page = _serialize_my_profile_tab_page(
        user, "saved", offset=0, limit=PROFILE_MEDIA_PAGE_SIZE, request=request
    )
    submissions_page = _serialize_my_profile_tab_page(
        user, "submissions", offset=0, limit=PROFILE_MEDIA_PAGE_SIZE, request=request
    )

    live_followers_count = CreatorFollow.objects.filter(creator=user).count()
    live_following_count = CreatorFollow.objects.filter(follower=user).count()

    return UserProfileOutput(
        id=str(user.id),
        username=user.username,
        full_name=user.full_name,
        email=user.email,
        country_code=user.country_code,
        avatar_url=_clean_avatar_url(user.avatar_url),
        bio=user.bio
        or "Sharing intentional Tadabbur reflections, Qur'an insights, and Fajr reminders for daily peace.",
        specialty=user.specialty or "Tadabbur",
        institution=user.institution or "Barakah Sanctuary",
        is_email_verified=user.is_email_verified,
        is_verified_creator=user.is_verified_creator,
        role=user.role,
        is_staff=bool(user.is_staff or user.is_superuser),
        notifications_enabled=bool(getattr(user, "notifications_enabled", False)),
        badge_title=user.badge_title or "",
        daily_watch_limit=user.daily_watch_limit,
        extra_quota_granted=int(watch_session.extra_quota_granted),
        effective_limit=int(watch_session.effective_limit),
        watched_today=watched_today,
        remaining_today=remaining_today,
        followers_count=live_followers_count,
        following_count=live_following_count,
        uploads_count=lectures_page.total_count,
        saved_count=saved_page.total_count,
        submissions_count=submissions_page.total_count,
        lectures=lectures_page.items,
        saved_items=saved_page.items,
        submissions=submissions_page.items,
        lectures_has_more=lectures_page.has_more,
        saved_has_more=saved_page.has_more,
        submissions_has_more=submissions_page.has_more,
    )


@profiles_router.get("/me", response=UserProfileOutput)
@rate_limit("profile_me_read", limit=60, window_seconds=60)
def get_my_profile(request: HttpRequest):
    """Protected Endpoint: Returns the current authenticated user's profile, stats, and initial 5 items per tab."""
    user = require_authenticated_user(request)
    return _serialize_user_profile(user, request=request)


@profiles_router.get("/me/items", response=ProfileMediaPageSchema)
@rate_limit("profile_me_items_read", limit=120, window_seconds=60)
def get_my_profile_items(
    request: HttpRequest,
    tab: str = "lectures",
    offset: int = 0,
    limit: int = PROFILE_MEDIA_PAGE_SIZE,
):
    """Protected Paginated Endpoint: Fetches 5 items at a time for `/profile` infinite scroll."""
    user = require_authenticated_user(request)
    return _serialize_my_profile_tab_page(
        user, tab, offset=offset, limit=limit, request=request
    )


@profiles_router.patch("/me/watch-limit", response=UserProfileOutput)
@rate_limit("profile_watch_limit", limit=20, window_seconds=60)
def update_watch_limit(request, payload: UpdateWatchLimitInput):
    """Protected Endpoint: Updates the logged-in user's Daily Mindful Watch Limit (30, 50, or 75 clips/day) and returns the updated profile."""
    user = require_authenticated_user(request)
    user.daily_watch_limit = payload.daily_watch_limit
    user.save(update_fields=["daily_watch_limit"])
    return _serialize_user_profile(user)


@profiles_router.patch("/me", response=UserProfileOutput)
@rate_limit("profile_update", limit=25, window_seconds=60)
def update_my_profile(request, payload: UpdateProfileInput):
    """
    Protected Endpoint: Updates the logged-in user's display name, username/handle,
    avatar (photo Data URL or preset URL), bio, specialty, institution, and badge title.
    """
    user = require_authenticated_user(request)
    updated_fields: list[str] = []

    if payload.full_name is not None:
        clean_name = payload.full_name.strip()
        if len(clean_name) < 2:
            raise StructuredAPIError(
                status_code=400,
                code="INVALID_FULL_NAME",
                message="Display name must be at least 2 characters.",
                field_errors={"full_name": "Enter at least 2 characters."},
            )
        user.full_name = clean_name
        updated_fields.append("full_name")

    if payload.username is not None:
        raw_handle = payload.username.strip().lstrip("@").lower()
        clean_handle = re.sub(r"[^a-z0-9._-]+", "", raw_handle)
        if len(clean_handle) < 3:
            raise StructuredAPIError(
                status_code=400,
                code="INVALID_USERNAME",
                message="Handle must be at least 3 characters (letters, numbers, dots, or hyphens).",
                field_errors={"username": "Handle must be at least 3 characters."},
            )
        if (
            User.objects.filter(username__iexact=clean_handle)
            .exclude(id=user.id)
            .exists()
        ):
            raise StructuredAPIError(
                status_code=409,
                code="USERNAME_TAKEN",
                message="That handle is already taken by another member.",
                field_errors={"username": "This handle is already in use."},
            )
        user.username = clean_handle
        updated_fields.append("username")

    if payload.bio is not None:
        user.bio = payload.bio.strip()[:320]
        updated_fields.append("bio")

    if payload.avatar_url is not None:
        raw_avatar = payload.avatar_url.strip()
        if raw_avatar:
            lowered_avatar = raw_avatar.lower()
            if lowered_avatar.startswith("data:"):
                raise StructuredAPIError(
                    status_code=400,
                    code="INVALID_AVATAR_URL",
                    message="Please upload your profile photo directly instead of sending base64 image data.",
                    field_errors={"avatar_url": "Inline base64 images are not accepted."},
                )
            if (
                not (lowered_avatar.startswith("https://") or lowered_avatar.startswith("http://"))
                or len(raw_avatar) > MAX_AVATAR_URL_LENGTH
            ):
                raise StructuredAPIError(
                    status_code=400,
                    code="INVALID_AVATAR_URL",
                    message="Avatar URL must be a valid HTTP(S) image link.",
                    field_errors={"avatar_url": "Invalid avatar URL."},
                )
        user.avatar_url = _clean_avatar_url(raw_avatar)
        updated_fields.append("avatar_url")

    if payload.specialty is not None:
        user.specialty = payload.specialty.strip()[:80]
        updated_fields.append("specialty")

    if payload.institution is not None:
        user.institution = payload.institution.strip()[:140]
        updated_fields.append("institution")

    if payload.badge_title is not None:
        user.badge_title = payload.badge_title.strip()[:80]
        updated_fields.append("badge_title")

    if payload.country_code is not None:
        clean_cc = payload.country_code.strip().upper()[:10]
        if clean_cc:
            user.country_code = clean_cc
            updated_fields.append("country_code")

    if payload.notifications_enabled is not None:
        user.notifications_enabled = bool(payload.notifications_enabled)
        updated_fields.append("notifications_enabled")

    if updated_fields:
        user.save(update_fields=updated_fields)

    return _serialize_user_profile(user)


@profiles_router.post("/me/avatar", response=UserProfileOutput)
@rate_limit("profile_avatar_upload", limit=15, window_seconds=60)
def upload_my_avatar(request: HttpRequest, file: UploadedFile = File(...)):
    """
    Protected Multipart Endpoint: Validates real image contents (Pillow decode, <= 5 MB),
    stores the avatar through Django `default_storage` (S3 + CloudFront when enabled),
    and updates `user.avatar_url` with `default_storage.url(...)`.
    """
    user = require_authenticated_user(request)
    try:
        _kind, canonical_ext = validate_uploaded_media(
            file,
            allowed_kinds=("image",),
            max_bytes=MAX_AVATAR_FILE_BYTES,
        )
    except DjangoValidationError as exc:
        msg = exc.messages[0] if getattr(exc, "messages", None) else str(exc)
        raise StructuredAPIError(
            status_code=400,
            code="INVALID_AVATAR_UPLOAD",
            message=msg,
            field_errors={"file": msg},
        ) from exc

    rel_path = f"avatars/{user.id}/{uuid.uuid4().hex}{canonical_ext}"
    file.content_type = SAFE_CONTENT_TYPES[canonical_ext]
    saved_key = default_storage.save(rel_path, file)
    storage_url = default_storage.url(saved_key)
    resolved_url = (
        request.build_absolute_uri(storage_url)
        if storage_url.startswith("/")
        else storage_url
    )
    user.avatar_url = resolved_url
    user.save(update_fields=["avatar_url"])
    return _serialize_user_profile(user)


def _extract_user_avatar_storage_key(avatar_url: str, user_id) -> str | None:
    """Extracts the relative storage key for a user's private avatar (`avatars/<user_id>/...`)."""
    clean = (avatar_url or "").strip()
    if not clean:
        return None
    path = urlparse(clean).path.lstrip("/")
    if path.startswith("media/"):
        path = path[len("media/") :]
    expected_prefix = f"avatars/{user_id}/"
    if path.startswith(expected_prefix) and ".." not in path:
        return path
    return None


@profiles_router.post("/me/delete")
@rate_limit("account_delete", limit=5, window_seconds=300)
def delete_my_account(
    request: HttpRequest,
    response: HttpResponse,
    payload: DeleteAccountInput,
):
    """
    Protected Endpoint: Permanently deletes the authenticated user's account, personal data,
    saved collections, comments, uploads, and private S3 media after verifying their current
    password and explicit `"DELETE"` confirmation. Also recalculates affected counts on remaining
    clips and creator profiles so aggregate metrics never drift.
    """
    user = require_authenticated_user(request)
    if user.is_superuser:
        raise StructuredAPIError(
            status_code=403,
            code="SUPERUSER_DELETE_BLOCKED",
            message="Administrator accounts must be removed from the admin console.",
        )

    if payload.confirm_text.strip().upper() != "DELETE":
        raise StructuredAPIError(
            status_code=400,
            code="INVALID_CONFIRMATION",
            message='Please type "DELETE" to confirm permanent account removal.',
            field_errors={
                "confirm_text": 'Type "DELETE" in all caps to confirm.'
            },
        )

    if not user.check_password(payload.password):
        raise StructuredAPIError(
            status_code=401,
            code="INVALID_PASSWORD",
            message="Incorrect password. Please check your password and try again.",
            field_errors={"password": "Incorrect password."},
        )

    user_id = user.id
    optional_reason = (payload.reason or "").strip()[:200]
    keys_to_delete: list[str] = []

    with transaction.atomic():
        # all_objects: soft-deleted clips must be swept up too, or account
        # deletion would leave their rows and S3 media behind forever.
        user_clips = list(
            Clip.all_objects.filter(creator=user).only(
                "id", "video_file", "poster_image"
            )
        )
        user_clip_ids = {c.id for c in user_clips}

        # Collect affected IDs on OTHER users' clips, comments, and profiles before cascade delete
        liked_clip_ids = set(
            ClipLike.objects.filter(user=user)
            .exclude(clip_id__in=user_clip_ids)
            .values_list("clip_id", flat=True)
        )
        saved_clip_ids = set(
            SavedClip.objects.filter(user=user)
            .exclude(clip_id__in=user_clip_ids)
            .values_list("clip_id", flat=True)
        )
        reshared_clip_ids = set(
            ClipReshare.objects.filter(user=user)
            .exclude(clip_id__in=user_clip_ids)
            .values_list("clip_id", flat=True)
        )
        commented_clip_ids = set(
            Comment.objects.filter(author=user)
            .exclude(clip_id__in=user_clip_ids)
            .values_list("clip_id", flat=True)
        )
        liked_comment_ids = set(
            CommentLike.objects.filter(user=user)
            .exclude(comment__author=user)
            .exclude(comment__clip_id__in=user_clip_ids)
            .values_list("comment_id", flat=True)
        )
        followed_creator_ids = set(
            CreatorFollow.objects.filter(follower=user).values_list(
                "creator_id", flat=True
            )
        )
        follower_user_ids = set(
            CreatorFollow.objects.filter(creator=user).values_list(
                "follower_id", flat=True
            )
        )

        # Gather candidate S3 storage keys owned by this user
        candidate_media_keys: set[str] = set()
        avatar_key = _extract_user_avatar_storage_key(user.avatar_url, user_id)
        if avatar_key:
            keys_to_delete.append(avatar_key)

        candidate_media_keys |= public_keys_for_clips(user_clips)

        # Permanently delete the User row (cascades all owned clips, collections, saves, follows, sessions, OTPs)
        user.delete()

        # Only delete S3 media keys that are no longer referenced by ANY remaining clip or media asset.
        # all_objects: a soft-deleted clip still points at its media, so it has
        # to count as a reference or we would delete a file still in use.
        keys_to_delete.extend(sorted(unreferenced_keys(candidate_media_keys)))

        # Recalculate exact live counts on affected remaining records
        for cid in liked_clip_ids:
            Clip.objects.filter(id=cid).update(
                likes_count=ClipLike.objects.filter(clip_id=cid).count()
            )
        for cid in saved_clip_ids:
            Clip.objects.filter(id=cid).update(
                saves_count=SavedClip.objects.filter(clip_id=cid)
                .values("user_id")
                .distinct()
                .count()
            )
        for cid in reshared_clip_ids:
            Clip.objects.filter(id=cid).update(
                reshares_count=ClipReshare.objects.filter(clip_id=cid).count()
            )
        for cid in commented_clip_ids:
            Clip.objects.filter(id=cid).update(
                comments_count=Comment.objects.filter(
                    clip_id=cid, is_hidden_by_moderation=False
                ).count()
            )
        for com_id in liked_comment_ids:
            Comment.objects.filter(id=com_id).update(
                likes_count=CommentLike.objects.filter(comment_id=com_id).count()
            )
        for uid in followed_creator_ids:
            User.objects.filter(id=uid).update(
                followers_count=CreatorFollow.objects.filter(creator_id=uid).count()
            )
        for uid in follower_user_ids:
            User.objects.filter(id=uid).update(
                following_count=CreatorFollow.objects.filter(follower_id=uid).count()
            )

        for clip_id in user_clip_ids:
            transaction.on_commit(lambda cid=clip_id: delete_hls_package(cid))

        if keys_to_delete:
            def _cleanup_storage_keys(keys: list[str]) -> None:
                for storage_key in keys:
                    try:
                        default_storage.delete(storage_key)
                    except Exception:
                        logger.warning(
                            "Failed to delete S3 object %s during account deletion",
                            storage_key,
                            exc_info=True,
                        )

            transaction.on_commit(lambda: _cleanup_storage_keys(list(keys_to_delete)))

    django_logout(request)
    _clear_auth_cookies(response)

    logger.info(
        "Account permanently deleted (user_id=%s, reason=%s, media_cleaned=%d)",
        user_id,
        optional_reason or "unspecified",
        len(keys_to_delete),
    )
    return {
        "status": "deleted",
        "message": "Your Barakah account and personal data have been permanently removed.",
    }


def _extract_speaker_citation(clip: Clip, uploader_name: str) -> str:
    """Speaker citation UI is disabled for now; always return empty string."""
    return ""


@profiles_router.get("/creators/{username}", response=PublicCreatorProfileOutput)
@rate_limit("creator_profile_read", limit=120, window_seconds=60)
def get_public_creator_profile(
    request: HttpRequest,
    username: str,
    tab: str = "all",
    topic: str = "",
    offset: int = 0,
    limit: int = PROFILE_MEDIA_PAGE_SIZE,
):
    """
    Returns a real onboarded user's public Creator Profile (`/creator/{username}`),
    backed 100% by their `User` record, live `CreatorFollow` stats, and paginated
    approved `Clip` uploads (default 5 per request for instant loading + infinite scroll).
    """
    clean_username = username.strip().lstrip("@").lower()
    creator = User.objects.filter(username__iexact=clean_username).first()
    if not creator:
        raise StructuredAPIError(
            status_code=404,
            code="CREATOR_NOT_FOUND",
            message=f"No member profile found for @{clean_username}.",
        )

    current_user = get_optional_user(request)
    is_self = bool(current_user and current_user.id == creator.id)
    is_following = False
    alerts_on = False
    if current_user and not is_self:
        follow_rel = CreatorFollow.objects.filter(
            follower=current_user, creator=creator
        ).first()
        if follow_rel:
            is_following = True
            alerts_on = follow_rel.notifications_enabled

    live_followers = CreatorFollow.objects.filter(creator=creator).count()
    live_following = CreatorFollow.objects.filter(follower=creator).count()

    base_qs = Clip.objects.filter(
        creator=creator,
        verification_status=Clip.VerificationStatus.APPROVED,
    ).order_by("-created_at")

    # Compute exact counts and available topic chips via a single lightweight column query
    lectures_count = 0
    reels_count = 0
    posts_count = 0
    topics_seen: list[str] = []
    meta_rows = (
        base_qs.order_by()
        .values("format", "category_label", "filter_key")
        .annotate(total=Count("id"), latest=Max("created_at"))
        .order_by("-latest")
    )
    uploads_count = 0
    for row in meta_rows:
        uploads_count += row["total"]
        if row["format"] == Clip.FormatChoices.LECTURE_URL:
            lectures_count += row["total"]
        elif row["format"] == Clip.FormatChoices.POST:
            posts_count += row["total"]
        else:
            reels_count += row["total"]
        label = row["category_label"] or row["filter_key"] or "Reflection"
        topic_tag = label.split("•")[0].strip()
        if topic_tag and topic_tag not in topics_seen:
            topics_seen.append(topic_tag)

    # Apply requested format tab and topic filters before slicing 5 items
    clean_tab = (tab or "all").strip().lower()
    clean_topic = (topic or "").strip()
    filtered_qs = base_qs
    if clean_tab == "lectures":
        filtered_qs = filtered_qs.filter(format=Clip.FormatChoices.LECTURE_URL)
    elif clean_tab == "reels":
        filtered_qs = filtered_qs.exclude(
            format__in=[Clip.FormatChoices.LECTURE_URL, Clip.FormatChoices.POST]
        )
    elif clean_tab == "posts":
        filtered_qs = filtered_qs.filter(format=Clip.FormatChoices.POST)

    safe_offset = max(0, int(offset))
    safe_limit = max(1, min(int(limit), 50))

    if clean_topic and clean_topic.lower() not in ("all", "all topics"):
        matching_ids = [
            clip_id
            for clip_id, cat_label, fkey in filtered_qs.values_list(
                "id", "category_label", "filter_key"
            )
            if (cat_label or fkey or "Reflection").split("•")[0].strip().lower()
            == clean_topic.lower()
        ]
        total_filtered_count = len(matching_ids)
        page_ids = matching_ids[safe_offset : safe_offset + safe_limit]
        page_clips = list(filtered_qs.filter(id__in=page_ids))
    else:
        total_filtered_count = filtered_qs.count()
        page_clips = list(filtered_qs[safe_offset : safe_offset + safe_limit])

    media_items: list[CreatorMediaItemSchema] = []
    for clip in page_clips:
        if clip.format == Clip.FormatChoices.LECTURE_URL:
            fmt_tab: Literal["lectures", "reels", "posts"] = "lectures"
        elif clip.format == Clip.FormatChoices.POST:
            fmt_tab = "posts"
        else:
            fmt_tab = "reels"

        topic_tag = (
            (clip.category_label or clip.filter_key or "Reflection")
            .split("•")[0]
            .strip()
        )
        media_items.append(
            CreatorMediaItemSchema(
                id=str(clip.id),
                format_tab=fmt_tab,
                topic_tag=topic_tag,
                title=clip.title or clip.caption[:65],
                caption=clip.caption,
                speaker_citation=_extract_speaker_citation(clip, creator.full_name),
                duration=_format_duration_mmss(clip.duration_seconds),
                duration_seconds=clip.duration_seconds,
                views=_format_compact_views(clip.views_count),
                views_count=clip.views_count,
                likes_count=clip.likes_count,
                image_url=resolve_cdn_thumbnail_url(clip.resolved_thumbnail_url, clip.resolved_poster_url),
                video_url=resolve_cdn_video_url(clip.resolved_video_url, request=request),
                created_at_iso=clip.created_at.isoformat(),
            )
        )

    next_offset = safe_offset + len(media_items)
    has_more = next_offset < total_filtered_count

    raw_badge = (creator.badge_title or "").strip()
    if not raw_badge or "scholar" in raw_badge.lower():
        badge_title = (
            "Verified Creator" if creator.is_verified_creator else "Community Member"
        )
    else:
        badge_title = raw_badge

    return PublicCreatorProfileOutput(
        slug=creator.username,
        name=creator.full_name or creator.username,
        handle=f"@{creator.username}",
        badge_title=badge_title,
        is_verified_creator=creator.is_verified_creator,
        is_self=is_self,
        specialty=(creator.specialty or "").strip(),
        institution=(creator.institution or "").strip(),
        avatar=_clean_avatar_url(creator.avatar_url),
        bio=(creator.bio or "").strip(),
        uploads_count=uploads_count,
        followers=_format_compact_views(live_followers),
        followers_count=live_followers,
        following=_format_compact_views(live_following),
        following_count=live_following,
        lectures_count=lectures_count,
        reels_count=reels_count,
        posts_count=posts_count,
        topics=topics_seen,
        is_following=is_following,
        alerts_on=alerts_on,
        items=media_items,
        total_filtered_count=total_filtered_count,
        has_more=has_more,
        next_offset=next_offset if has_more else None,
    )


def _is_trusted_avatar_url(url: str) -> bool:
    """Only our own storage/CDN and Google's avatar host may be fetched server-side."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host:
        return False
    if host.endswith(".googleusercontent.com"):
        return True
    trusted = {
        urlparse(configured if "//" in configured else f"//{configured}").hostname
        for configured in (
            getattr(settings, "AWS_S3_CUSTOM_DOMAIN", None) or "",
            getattr(settings, "BARAKAH_CDN_BASE_URL", ""),
            getattr(settings, "AWS_S3_ENDPOINT_URL", None) or "",
        )
        if configured
    }
    bucket = getattr(settings, "AWS_STORAGE_BUCKET_NAME", "")
    if bucket:
        region = getattr(settings, "AWS_S3_REGION_NAME", "us-east-1")
        trusted |= {f"{bucket}.s3.amazonaws.com", f"{bucket}.s3.{region}.amazonaws.com"}
    return host in trusted


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


@profiles_router.get("/creators/{username}/og-avatar.jpg")
@rate_limit("creator_og_avatar", limit=180, window_seconds=60)
def get_creator_og_avatar(request: HttpRequest, username: str):
    """
    Returns a clean 360x360 square JPEG version of the creator's profile avatar
    for Open Graph / social profile link cards (converting WebP/PNG/relative media cleanly).
    """
    from apps.moderation.media import convert_image_bytes_to_jpeg

    clean_username = username.strip().lstrip("@").lower()
    creator = User.objects.filter(username__iexact=clean_username, is_active=True).first()
    if not creator:
        return HttpResponse(status=404)

    raw_avatar = _clean_avatar_url(creator.avatar_url)
    if not raw_avatar:
        return HttpResponse(status=404)

    raw_bytes: bytes | None = None
    try:
        parsed = urlparse(raw_avatar)
        if parsed.netloc == request.get_host() and parsed.path.startswith("/media/"):
            # Locally stored avatar: read it from storage, never over the network
            rel_key = parsed.path[len("/media/") :].lstrip("/")
            if rel_key and default_storage.exists(rel_key):
                with default_storage.open(rel_key, "rb") as fh:
                    raw_bytes = fh.read(5_000_000)
        elif _is_trusted_avatar_url(raw_avatar):
            req = urllib.request.Request(
                raw_avatar, headers={"User-Agent": "BarakahPreviewBot/1.0"}
            )
            with urllib.request.build_opener(_NoRedirect).open(req, timeout=5) as resp:
                raw_bytes = resp.read(5_000_000)
    except Exception:
        raw_bytes = None

    if not raw_bytes:
        return HttpResponse(status=404)

    jpeg_bytes = convert_image_bytes_to_jpeg(raw_bytes, square_size=360, quality=88)
    if not jpeg_bytes:
        return HttpResponse(status=404)

    resp = HttpResponse(jpeg_bytes, content_type="image/jpeg")
    resp["Cache-Control"] = "public, max-age=3600, s-maxage=86400"
    return resp


@profiles_router.get(
    "/creators/{username}/watch",
    response=CreatorWatchResponseSchema,
)
@rate_limit("creator_watch_read", limit=90, window_seconds=60)
def get_creator_watch_queue(
    request: HttpRequest,
    username: str,
    focus_clip_id: str = "",
    tab: str = "all",
    topic: str = "",
    cursor: int = 0,
    limit: int = CREATOR_WATCH_PAGE_SIZE,
):
    """
    Quota-exempt Creator Profile viewer endpoint (`/creator/{username}/watch`):
    Returns this uploader's approved playable clips filtered by active tab/topic.

    Paginated: only a window of clips is hydrated and serialized per request.
    Previously this returned a creator's ENTIRE catalogue in one response, so a
    prolific uploader's profile serialized thousands of clips (media assets
    prefetched) on every open. The ordered id list is still read in full, but
    that is three small columns and no joins, which is what lets `total_count`
    and the focused clip's absolute position stay exact.
    """
    clean_username = username.strip().lstrip("@").lower()
    creator = User.objects.filter(username__iexact=clean_username).first()
    if not creator:
        raise StructuredAPIError(
            status_code=404,
            code="CREATOR_NOT_FOUND",
            message=f"No member profile found for @{clean_username}.",
        )

    clean_focus = focus_clip_id.strip()
    clean_tab = tab.strip().lower() or "all"
    clean_topic = topic.strip()
    max_cap = getattr(settings, "BARAKAH_MAX_CLIP_DURATION_SECONDS", 180)

    current_user = get_optional_user(request)
    liked_clip_ids: set[str] = set()
    saved_clip_ids: set[str] = set()
    reshared_clip_ids: set[str] = set()
    is_following_creator = False
    if current_user:
        # Interaction flags are hydrated below, scoped to the clips being served.
        if current_user.id != creator.id:
            is_following_creator = CreatorFollow.objects.filter(
                follower=current_user, creator=creator
            ).exists()

    qs = (
        Clip.objects.filter(
            creator=creator,
            verification_status=Clip.VerificationStatus.APPROVED,
        )
        .filter(~Q(video_url="") | ~Q(poster_url=""))
        .prefetch_related("media_assets")
        .order_by("-created_at")
    )
    if clean_tab == "lectures":
        qs = qs.filter(format=Clip.FormatChoices.LECTURE_URL)
    elif clean_tab == "reels":
        qs = qs.filter(format=Clip.FormatChoices.REEL)
    elif clean_tab == "posts":
        qs = qs.filter(format=Clip.FormatChoices.POST)

    # Read ONLY the ordering/filtering columns, not whole rows: three small
    # columns with no joins and no media_assets prefetch. This keeps the exact
    # total and the focused clip's absolute position while costing a fraction
    # of hydrating the full catalogue.
    id_rows = list(qs.values_list("id", "category_label", "filter_key"))
    if clean_topic and clean_topic.lower() != "all":
        wanted_topic = clean_topic.lower()
        id_rows = [
            row
            for row in id_rows
            if (row[1] or row[2] or "").split("•")[0].strip().lower() == wanted_topic
        ]

    ordered_ids = [row[0] for row in id_rows]

    focus_uuid = parse_uuid_or_none(clean_focus) if clean_focus else None
    if focus_uuid and focus_uuid not in ordered_ids:
        focus_exists = (
            Clip.objects.filter(
                id=focus_uuid,
                creator=creator,
                verification_status=Clip.VerificationStatus.APPROVED,
            )
            .filter(~Q(video_url="") | ~Q(poster_url=""))
            .exists()
        )
        if focus_exists:
            ordered_ids = [focus_uuid] + ordered_ids

    total_count = len(ordered_ids)

    # Open the window on the focused clip so deep-linking still lands correctly
    # without shipping every clip before it.
    safe_limit = max(1, min(int(limit), CREATOR_WATCH_MAX_PAGE_SIZE))
    if cursor:
        start_idx = max(0, min(int(cursor), total_count))
    elif focus_uuid and focus_uuid in ordered_ids:
        start_idx = max(0, ordered_ids.index(focus_uuid) - CREATOR_WATCH_FOCUS_LEAD_IN)
    else:
        start_idx = 0
    end_idx = min(start_idx + safe_limit, total_count)
    window_ids = ordered_ids[start_idx:end_idx]

    # Hydrate full rows for the window only.
    clip_by_id = {
        c.id: c
        for c in Clip.objects.filter(id__in=window_ids)
        .select_related("creator")
        .prefetch_related("media_assets")
    }
    candidate_clips = [clip_by_id[cid] for cid in window_ids if cid in clip_by_id]

    # Hydrate the viewer's interaction flags for the clips actually being served.
    # Scoped by id, these ride the (user, clip) unique indexes and stay bounded by
    # the response size rather than the viewer's lifetime history.
    if current_user and candidate_clips:
        candidate_ids = [c.id for c in candidate_clips]
        liked_clip_ids = {
            str(cid)
            for cid in ClipLike.objects.filter(
                user=current_user, clip_id__in=candidate_ids
            ).values_list("clip_id", flat=True)
        }
        saved_clip_ids = {
            str(cid)
            for cid in SavedClip.objects.filter(
                user=current_user, clip_id__in=candidate_ids
            ).values_list("clip_id", flat=True)
        }
        reshared_clip_ids = {
            str(cid)
            for cid in ClipReshare.objects.filter(
                user=current_user, clip_id__in=candidate_ids
            ).values_list("clip_id", flat=True)
        }

    serialized_clips: list[FeedClipSchema] = []
    seen_ids: set[str] = set()
    creator_display = creator.full_name or creator.username

    for clip in candidate_clips:
        cid = str(clip.id)
        if cid in seen_ids:
            continue
        resolved_video = resolve_cdn_video_url(clip.resolved_video_url, request=request)
        media_type, media_urls = resolve_clip_media_payload(clip)
        if media_type == "VIDEO" and not resolved_video:
            continue
        if media_type == "IMAGE" and not media_urls:
            continue
        seen_ids.add(cid)

        tags = (
            [str(t) for t in clip.topic_tags if str(t).strip()]
            if isinstance(clip.topic_tags, list)
            else []
        )
        serialized_clips.append(
            FeedClipSchema(
                id=cid,
                title=clip.title or clip.caption[:60],
                video_src=resolved_video,
                cdn_video_src=resolved_video,
                hls_url=resolve_cdn_hls_url(clip.resolved_hls_url, request=request),
                poster_url=resolve_cdn_poster_url(clip.resolved_poster_url),
                media_type=media_type,
                media_urls=media_urls,
                aspect_ratio=(clip.aspect_ratio or "9:16"),
                scholar=creator_display,
                scholar_slug=creator.username,
                speaker_citation=_extract_speaker_citation(clip, creator_display),
                topic_label=(clip.category_label or clip.filter_key or "Tadabbur").split("•")[0].strip(),
                is_own_upload=bool(current_user and current_user.id == creator.id),
                is_verified=bool(creator.is_verified_creator),
                institute=(creator.institution or "").strip(),
                avatar=_clean_avatar_url(creator.avatar_url),
                arabic_ayah=(clip.arabic_ayah or "").strip(),
                ayah_ref=(clip.quran_reference or "").strip(),
                caption=clip.caption,
                tags=tags,
                likes_count=clip.likes_count,
                comments_count=clip.comments_count,
                saves_count=clip.saves_count,
                reshares_count=getattr(clip, "reshares_count", 0),
                is_liked=cid in liked_clip_ids,
                is_saved=cid in saved_clip_ids,
                is_reshared=cid in reshared_clip_ids,
                is_following=is_following_creator,
                duration_seconds=min(int(clip.duration_seconds or 30), max_cap),
                max_duration_seconds=max_cap,
            )
        )

    initial_index = 0
    if clean_focus:
        for idx, item in enumerate(serialized_clips):
            if item.id == clean_focus:
                initial_index = idx
                break

    # `total_count` is the creator's whole filtered catalogue (so the UI can
    # still say "1 of 412"); `initial_index` is relative to THIS window.
    has_more = end_idx < total_count

    return CreatorWatchResponseSchema(
        slug=creator.username,
        creator_name=creator_display,
        creator_handle=f"@{creator.username}",
        back_href=f"/creator/{creator.username}",
        total_count=total_count,
        initial_index=initial_index,
        cursor=start_idx,
        next_cursor=end_idx if has_more else None,
        has_more=has_more,
        clips=serialized_clips,
    )


@profiles_router.post("/creators/{username}/follow")
@rate_limit("creator_follow", limit=30, window_seconds=60)
def toggle_creator_follow(
    request,
    username: str,
    action: str = "toggle_alerts_or_follow",
):
    """
    Protected Endpoint: Toggles following a real user (`action='toggle_follow'`)
    or toggles notification alerts (`action='toggle_alerts'`). Never creates ghost users
    and prevents following oneself.
    """
    user = require_authenticated_user(request)
    clean_slug = username.strip().lstrip("@").lower()
    creator = User.objects.filter(username__iexact=clean_slug).first()
    if not creator:
        raise StructuredAPIError(
            status_code=404,
            code="CREATOR_NOT_FOUND",
            message=f"No member profile found for @{clean_slug}.",
        )
    if creator.id == user.id:
        raise StructuredAPIError(
            status_code=400,
            code="CANNOT_FOLLOW_SELF",
            message="You cannot follow your own profile.",
        )

    with transaction.atomic():
        existing = (
            CreatorFollow.objects.select_for_update()
            .filter(follower=user, creator=creator)
            .first()
        )

        if action == "toggle_alerts":
            if existing:
                existing.notifications_enabled = not existing.notifications_enabled
                existing.save(update_fields=["notifications_enabled", "updated_at"])
                is_following = True
                alerts_on = existing.notifications_enabled
            else:
                try:
                    with transaction.atomic():
                        CreatorFollow.objects.create(
                            follower=user,
                            creator=creator,
                            notifications_enabled=True,
                        )
                except IntegrityError:
                    CreatorFollow.objects.filter(
                        follower=user, creator=creator
                    ).update(notifications_enabled=True)
                is_following = True
                alerts_on = True
        else:
            if existing:
                existing.delete()
                is_following = False
                alerts_on = False
            else:
                try:
                    with transaction.atomic():
                        CreatorFollow.objects.create(
                            follower=user,
                            creator=creator,
                            notifications_enabled=False,
                        )
                except IntegrityError:
                    pass
                is_following = True
                alerts_on = False

        live_creator_followers = CreatorFollow.objects.filter(creator=creator).count()
        live_user_following = CreatorFollow.objects.filter(follower=user).count()
        User.objects.filter(id=creator.id).update(followers_count=live_creator_followers)
        User.objects.filter(id=user.id).update(following_count=live_user_following)

    return {
        "status": "ok",
        "creator": creator.username,
        "is_following": is_following,
        "alerts_on": alerts_on,
        "followers_count": live_creator_followers,
    }
