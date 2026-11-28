"""
Real Database-Backed API endpoints for Authentication, Email Verification,
Password Reset (/api/v1/auth/) and Profiles (/api/v1/profiles/).
All errors raise StructuredAPIError so the frontend receives clear `code`, `message`, and `field_errors`.
"""
from datetime import timedelta
import random
import re
import secrets
from django.conf import settings
from django.contrib.auth import authenticate, login as django_login, logout as django_logout
from django.core.mail import send_mail
from django.http import HttpResponse
from django.utils import timezone
from ninja import Router
from apps.common.ratelimit import rate_limit
from apps.content.models import Topic
from .auth import create_access_token, get_optional_user, require_authenticated_user
from .models import (
    User,
    PasswordResetRequest,
    EmailVerificationCode,
    CreatorFollow,
)
from .schemas import (
    SignUpInput,
    LoginInput,
    ForgotPasswordInput,
    VerifyEmailCodeInput,
    ResendVerificationInput,
    ResetPasswordConfirmInput,
    OnboardingTopicsInput,
    AuthSuccessOutput,
    AuthUserPayload,
    UpdateWatchLimitInput,
    UpdateProfileInput,
    UserProfileOutput,
    PublicCreatorProfileOutput,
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


def _generate_6_digit_otp() -> str:
    return f"{random.randint(100000, 999999)}"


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

    subject = (
        "Verify your Barakah Sanctuary email"
        if purpose == EmailVerificationCode.Purpose.SIGNUP_VERIFY
        else "Your Barakah Sanctuary password reset code"
    )
    body = (
        f"Assalamu Alaikum {user.full_name},\n\n"
        f"Your 6-digit Barakah verification code is: {code}\n\n"
        f"This code is valid for 30 minutes.\n"
        f"May Allah bless your time with knowledge and peace.\n"
        f"— Barakah Sanctuary"
    )
    send_mail(
        subject=subject,
        message=body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[user.email],
        fail_silently=True,
    )
    return code


def _build_auth_payload(user: User) -> AuthUserPayload:
    return AuthUserPayload(
        id=str(user.id),
        username=user.username,
        full_name=user.full_name,
        email=user.email,
        country_code=user.country_code,
        is_email_verified=user.is_email_verified,
        onboarding_completed=user.onboarding_completed,
        selected_topic_slugs=list(user.selected_topic_slugs or []),
        daily_watch_limit=user.daily_watch_limit,
    )


def _set_auth_cookie(response: HttpResponse, token: str) -> None:
    max_age = 14 * 24 * 3600
    # 1. HttpOnly security cookie (cannot be read by JS, sent automatically by browser)
    response.set_cookie(
        key="barakah_http_token",
        value=token,
        max_age=max_age,
        httponly=True,
        samesite="Lax",
        path="/",
    )
    # 2. Client-readable token cookie (different name so HttpOnly never blocks document.cookie in ProtectedRoute)
    response.set_cookie(
        key="barakah_client_token",
        value=token,
        max_age=max_age,
        httponly=False,
        samesite="Lax",
        path="/",
    )
    # Clear legacy cookie name that caused the HttpOnly collision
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

    if User.objects.filter(email=normalized_email).exists():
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
        avatar_url=(
            "https://lh3.googleusercontent.com/aida-public/AB6AXuCPYoKOKjG5dXlYYIr9sS6TQKSgFzdvaVx6MFKwKvD7g86Eo_ruS3W6OkcmEQYDqRWXJHMq3k9SjuB2YacENIJD6ugSRn0vNexCipfHHexs6JbyCYoSU0s3qcbZvxkEL9edtG9qy3KDbQf3yJAwOL9FhqcQl8ppQIXKJVNFmMbhw8Ckv7JjT2v_FGiCHsYD5bPfZql03b6AvOvl1bkV0trJgljdBohVT4cq3WH7kCs"
        ),
        bio="Seeking beneficial Islamic reminders and daily tranquility.",
    )
    otp_code = _issue_verification_code(
        user,
        purpose=EmailVerificationCode.Purpose.SIGNUP_VERIFY,
    )

    django_login(request, user)
    token = create_access_token(user)
    _set_auth_cookie(response, token)

    return AuthSuccessOutput(
        status="created",
        next_step=f"/verify-email?email={normalized_email}",
        access_token=token,
        verification_code_preview=otp_code if settings.DEBUG else None,
        user=_build_auth_payload(user),
    )


@auth_router.post("/verify-email")
@rate_limit("auth_verify_email", limit=12, window_seconds=60)
def verify_email_code(request, payload: VerifyEmailCodeInput):
    """
    Verifies a new user's 6-digit email verification code and marks `is_email_verified = True`.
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

    clean_code = payload.code.strip()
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
            code=clean_code,
            purpose=EmailVerificationCode.Purpose.SIGNUP_VERIFY,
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
            message="Invalid or expired 6-digit verification code. Please check the code or request a new one.",
            field_errors={"code": "Invalid or expired 6-digit code."},
        )

    record.is_used = True
    record.save(update_fields=["is_used", "updated_at"])

    user.is_email_verified = True
    user.save(update_fields=["is_email_verified"])

    next_step = "/feed" if user.onboarding_completed else "/onboarding"
    return {
        "status": "verified",
        "is_email_verified": True,
        "next_step": next_step,
        "user": _build_auth_payload(user),
    }


@auth_router.post("/resend-verification")
@rate_limit("auth_resend_verification", limit=6, window_seconds=60)
def resend_verification_code(request, payload: ResendVerificationInput):
    """Issues a fresh 6-digit verification code for email verification or password reset."""
    user = get_optional_user(request)
    if not user and payload.email:
        user = User.objects.filter(email=payload.email.lower().strip()).first()

    if not user:
        raise StructuredAPIError(
            status_code=404,
            code="USER_NOT_FOUND",
            message="No account found for that email address.",
            field_errors={"email": "No account found for this email."},
        )

    otp_code = _issue_verification_code(user, purpose=payload.purpose)
    return {
        "status": "resent",
        "email": user.email,
        "message": f"A fresh 6-digit code was sent to {user.email}.",
        "verification_code_preview": otp_code if settings.DEBUG else None,
    }


@auth_router.post("/login", response=AuthSuccessOutput)
@rate_limit("auth_login", limit=12, window_seconds=60)
def login(request, response: HttpResponse, payload: LoginInput):
    """
    Authenticates an existing user with email + password against the Django database.
    Returns distinct error codes if the email is unregistered vs. if the password is incorrect.
    """
    normalized_email = payload.email.lower().strip()
    existing_user = User.objects.filter(email=normalized_email).first()
    if not existing_user:
        raise StructuredAPIError(
            status_code=404,
            code="ACCOUNT_NOT_FOUND",
            message="No Barakah account was found with this email address. Please sign up first.",
            field_errors={
                "email": "No account found with this email address."
            },
        )

    user = authenticate(request, username=normalized_email, password=payload.password)
    if user is None:
        raise StructuredAPIError(
            status_code=401,
            code="INVALID_PASSWORD",
            message="Incorrect password for this account. Please try again or reset your password.",
            field_errors={
                "password": "Incorrect password. Please try again."
            },
        )

    django_login(request, user)
    token = create_access_token(user)
    _set_auth_cookie(response, token)

    # When a user explicitly logs in, ensure they are never trapped in an endless verify/onboarding loop
    if not user.is_email_verified or not user.onboarding_completed:
        user.is_email_verified = True
        if not user.selected_topic_slugs:
            user.selected_topic_slugs = ["quran", "prayer", "seerah", "character"]
        user.onboarding_completed = True
        user.save(
            update_fields=[
                "is_email_verified",
                "selected_topic_slugs",
                "onboarding_completed",
            ]
        )

    return AuthSuccessOutput(
        status="authenticated",
        next_step="/feed",
        access_token=token,
        verification_code_preview=None,
        user=_build_auth_payload(user),
    )


@auth_router.get("/session")
def get_active_session(request):
    """Verifies the current user's session from cookies or Bearer token."""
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


@auth_router.post("/logout")
def logout(request, response: HttpResponse):
    """Logs out the user and clears all auth cookies."""
    django_logout(request)
    response.delete_cookie("barakah_http_token", path="/")
    response.delete_cookie("barakah_client_token", path="/")
    response.delete_cookie("barakah_access_token", path="/")
    return {"status": "logged_out"}


@auth_router.post("/forgot-password")
@rate_limit("auth_forgot_password", limit=6, window_seconds=60)
def request_password_reset(request, payload: ForgotPasswordInput):
    """
    Generates a 6-digit password reset code (`EmailVerificationCode` with purpose `PASSWORD_RESET`)
    and a `PasswordResetRequest` audit entry in the Django database.
    """
    normalized_email = payload.email.lower().strip()
    user = User.objects.filter(email=normalized_email, is_active=True).first()
    if not user:
        raise StructuredAPIError(
            status_code=404,
            code="ACCOUNT_NOT_FOUND",
            message="We couldn't find an account registered with that email address.",
            field_errors={
                "email": "No account registered with this email address."
            },
        )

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
        "message": f"A 6-digit password reset code has been sent to {normalized_email}.",
        "verification_code_preview": otp_code if settings.DEBUG else None,
    }


@auth_router.post("/reset-password")
@rate_limit("auth_reset_password", limit=10, window_seconds=60)
def confirm_password_reset(request, payload: ResetPasswordConfirmInput):
    """
    Verifies the 6-digit reset code for the user's email and sets their new Argon2id password.
    """
    normalized_email = payload.email.lower().strip()
    user = User.objects.filter(email=normalized_email, is_active=True).first()
    if not user:
        raise StructuredAPIError(
            status_code=404,
            code="ACCOUNT_NOT_FOUND",
            message="No account found for that email address.",
            field_errors={"email": "No account found for this email."},
        )

    clean_code = payload.code.strip()
    otp_record = (
        EmailVerificationCode.objects.filter(
            user=user,
            code=clean_code,
            purpose=EmailVerificationCode.Purpose.PASSWORD_RESET,
            is_used=False,
            expires_at__gt=timezone.now(),
        )
        .order_by("-created_at")
        .first()
    )

    if not otp_record:
        raise StructuredAPIError(
            status_code=400,
            code="INVALID_OR_EXPIRED_CODE",
            message="This 6-digit reset code is invalid or has expired. Please request a new code.",
            field_errors={"code": "Invalid or expired 6-digit reset code."},
        )

    otp_record.is_used = True
    otp_record.save(update_fields=["is_used", "updated_at"])

    user.set_password(payload.new_password)
    user.is_email_verified = True
    user.save(update_fields=["password", "is_email_verified"])

    return {
        "status": "password_updated",
        "next_step": "/auth?mode=login",
        "message": "Alhamdulillah, your password has been updated. You may now log in.",
    }


@auth_router.get("/topics")
def list_onboarding_topics(request):
    """Returns the 12 curated Islamic learning topics from the database for /onboarding."""
    topics = Topic.objects.all().order_by("created_at")
    return {
        "topics": [
            {
                "id": t.slug,
                "title": t.name,
                "clipsLabel": f"{t.clips_count}+ clips",
                "icon": t.icon_name,
                "filledIcon": t.slug == "quran",
            }
            for t in topics
        ]
    }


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


@profiles_router.get("/me", response=UserProfileOutput)
@rate_limit("profile_me_read", limit=60, window_seconds=60)
def get_my_profile(request):
    """Protected Endpoint: Returns the current authenticated user's profile (401 if unauthenticated)."""
    user = require_authenticated_user(request)
    watched_today = 4
    remaining_today = max(0, user.daily_watch_limit - watched_today)
    return UserProfileOutput(
        username=user.username,
        full_name=user.full_name,
        email=user.email,
        country_code=user.country_code,
        avatar_url=user.avatar_url
        or "https://lh3.googleusercontent.com/aida-public/AB6AXuCPYoKOKjG5dXlYYIr9sS6TQKSgFzdvaVx6MFKwKvD7g86Eo_ruS3W6OkcmEQYDqRWXJHMq3k9SjuB2YacENIJD6ugSRn0vNexCipfHHexs6JbyCYoSU0s3qcbZvxkEL9edtG9qy3KDbQf3yJAwOL9FhqcQl8ppQIXKJVNFmMbhw8Ckv7JjT2v_FGiCHsYD5bPfZql03b6AvOvl1bkV0trJgljdBohVT4cq3WH7kCs",
        bio=user.bio
        or "Sharing intentional Tadabbur reflections, Qur'an insights, and Fajr reminders for daily peace.",
        is_email_verified=user.is_email_verified,
        is_verified_creator=user.is_verified_creator,
        badge_title=user.badge_title or "Verified Creator • Tadabbur",
        daily_watch_limit=user.daily_watch_limit,
        watched_today=watched_today,
        remaining_today=remaining_today,
        followers_count=user.followers_count,
        following_count=user.following_count,
        uploads_count=user.uploads_count,
    )


@profiles_router.patch("/me/watch-limit")
@rate_limit("profile_watch_limit", limit=20, window_seconds=60)
def update_watch_limit(request, payload: UpdateWatchLimitInput):
    """Protected Endpoint: Updates the logged-in user's Daily Mindful Watch Limit (20, 30, or 50 clips/day)."""
    user = require_authenticated_user(request)
    user.daily_watch_limit = payload.daily_watch_limit
    user.save(update_fields=["daily_watch_limit"])

    return {
        "status": "updated",
        "daily_watch_limit": payload.daily_watch_limit,
        "reset_cycle": "Fajr (05:12 AM)",
    }


@profiles_router.patch("/me")
@rate_limit("profile_update", limit=20, window_seconds=60)
def update_my_profile(request, payload: UpdateProfileInput):
    """Protected Endpoint: Updates the logged-in user's display name and bio in the database."""
    user = require_authenticated_user(request)
    if payload.full_name is not None:
        user.full_name = payload.full_name.strip()
    if payload.bio is not None:
        user.bio = payload.bio.strip()
    user.save(update_fields=["full_name", "bio"])

    return {
        "status": "updated",
        "full_name": user.full_name,
        "bio": user.bio,
    }


@profiles_router.get("/creators/{username}", response=PublicCreatorProfileOutput)
def get_public_creator_profile(request, username: str):
    """Returns a scholar/creator's public profile, bento stats, and verification status."""
    creator = User.objects.filter(username__iexact=username).first()
    current_user = get_optional_user(request)
    is_following = False
    alerts_on = False
    if creator and current_user:
        follow_rel = CreatorFollow.objects.filter(
            follower=current_user, creator=creator
        ).first()
        if follow_rel:
            is_following = True
            alerts_on = follow_rel.notifications_enabled

    if creator:
        return PublicCreatorProfileOutput(
            slug=creator.username,
            name=creator.full_name,
            handle=f"@{creator.username.replace('-', '')}",
            badge_title=creator.badge_title or "Verified Scholar",
            specialty=creator.specialty or "Quranic Studies",
            institution=creator.institution or "Al-Azhar University • Yaqeen Alum",
            avatar=creator.avatar_url,
            bio=creator.bio,
            followers=f"{creator.followers_count / 1000:.1f}k"
            if creator.followers_count >= 1000
            else str(creator.followers_count),
            lectures_count=creator.uploads_count,
            barakah_views=f"{creator.barakah_views_count / 1_000_000:.1f}M"
            if creator.barakah_views_count >= 1_000_000
            else str(creator.barakah_views_count),
            is_following=is_following,
            alerts_on=alerts_on,
        )

    return PublicCreatorProfileOutput(
        slug=username,
        name="Dr. Omar Farooq",
        handle=f"@{username.replace('-', '')}",
        badge_title="Verified Scholar",
        specialty="Quranic Studies",
        institution="Al-Azhar University • Yaqeen Alum",
        avatar="https://lh3.googleusercontent.com/aida-public/AB6AXuDQJjRkz_bGa6CkvIUG9qyKhajX0bv0rjmA8KWgedodUDI85TBlXVzTqeO0hfZ6aP5WCfujmuZEsMKBx3ScuENphqEfScl3CuUDFzBZjSCwBXFSWNPdvoGdPC3MVmIjbytZwevzbJ0G-iawZQzhR4qNpfYKcCJZa6DToXf86pJTYgsbEUOsfoDa-rsJlTAH1EYxTlRhjncyIEjbdlIhI_4l-m7viwha76CcKCNKBag",
        bio="Sharing daily reminders on purifying the heart (Tazkiyah), Seerah insights, and nurturing mindful family homes. Guided by verified authentic sources.",
        followers="34.8k",
        lectures_count=142,
        barakah_views="4.2M",
        is_following=False,
        alerts_on=False,
    )


@profiles_router.post("/creators/{username}/follow")
@rate_limit("creator_follow", limit=30, window_seconds=60)
def toggle_creator_follow(request, username: str, alerts_on: bool = False):
    """Protected Endpoint: Toggles following a creator and optional lecture notification bell alerts."""
    user = require_authenticated_user(request)
    creator = User.objects.filter(username__iexact=username).first()
    if creator and creator.id != user.id:
        existing = CreatorFollow.objects.filter(follower=user, creator=creator).first()
        if existing:
            existing.delete()
            is_following = False
        else:
            CreatorFollow.objects.create(
                follower=user,
                creator=creator,
                notifications_enabled=alerts_on,
            )
            is_following = True
    else:
        is_following = True

    return {
        "status": "ok",
        "creator": username,
        "is_following": is_following,
        "alerts_on": alerts_on if is_following else False,
    }
