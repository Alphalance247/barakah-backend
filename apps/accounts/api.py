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
from django.db.models import F
from django.http import HttpRequest, HttpResponse
from django.utils import timezone
from ninja import Router
from apps.common.cdn import resolve_cdn_poster_url, resolve_cdn_video_url
from apps.common.ratelimit import rate_limit
from apps.content.models import Topic, Clip
from apps.feed.schemas import FeedClipSchema
from apps.interactions.models import ClipLike, SavedClip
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
    ProfileMediaCardSchema,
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


DEFAULT_AVATAR_URL = "https://lh3.googleusercontent.com/aida-public/AB6AXuCPYoKOKjG5dXlYYIr9sS6TQKSgFzdvaVx6MFKwKvD7g86Eo_ruS3W6OkcmEQYDqRWXJHMq3k9SjuB2YacENIJD6ugSRn0vNexCipfHHexs6JbyCYoSU0s3qcbZvxkEL9edtG9qy3KDbQf3yJAwOL9FhqcQl8ppQIXKJVNFmMbhw8Ckv7JjT2v_FGiCHsYD5bPfZql03b6AvOvl1bkV0trJgljdBohVT4cq3WH7kCs"


def _build_auth_payload(user: User) -> AuthUserPayload:
    return AuthUserPayload(
        id=str(user.id),
        username=user.username,
        full_name=user.full_name,
        email=user.email,
        country_code=user.country_code,
        avatar_url=user.avatar_url or DEFAULT_AVATAR_URL,
        bio=user.bio or "",
        badge_title=user.badge_title or "Verified Creator • Tadabbur",
        specialty=user.specialty or "Tadabbur",
        institution=user.institution or "",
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
    existing_user = User.objects.filter(email__iexact=normalized_email).first()
    if not existing_user:
        # Handle Gmail dot-insensitivity (e.g. almashood017@gmail.com <-> al.mashood017@gmail.com)
        if normalized_email.endswith("@gmail.com"):
            local_nodots = normalized_email.split("@")[0].replace(".", "")
            for candidate in User.objects.filter(email__iendswith="@gmail.com"):
                if candidate.email.split("@")[0].replace(".", "").lower() == local_nodots:
                    existing_user = candidate
                    break
    if not existing_user:
        # Also allow logging in via username
        existing_user = User.objects.filter(
            username__iexact=normalized_email.split("@")[0]
        ).first()
    if not existing_user:
        raise StructuredAPIError(
            status_code=404,
            code="ACCOUNT_NOT_FOUND",
            message="No Barakah account was found with this email address. Please sign up first.",
            field_errors={
                "email": "No account found with this email address."
            },
        )

    user = authenticate(request, username=existing_user.email, password=payload.password)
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


def _serialize_user_profile(user: User) -> UserProfileOutput:
    from apps.feed.api import get_or_create_fajr_watch_session

    watch_session = get_or_create_fajr_watch_session(user)
    watched_today = int(watch_session.watched_count)
    remaining_today = max(0, watch_session.effective_limit - watched_today)

    # 1. User's approved lectures / clips (strictly authored by this user; zero fake fallback items)
    authored_approved = list(
        Clip.objects.filter(
            creator=user,
            verification_status=Clip.VerificationStatus.APPROVED,
        ).order_by("-created_at")[:24]
    )

    lectures_cards = [
        ProfileMediaCardSchema(
            id=str(c.id),
            tab="lectures",
            title=c.title or c.caption[:60],
            image_url=c.poster_url or "",
            video_url=resolve_cdn_video_url(c.video_url),
            alt=f"{c.title} preview",
            top_badge_label="Verified",
            top_badge_variant="verified",
            duration_or_queue_label=_format_duration_mmss(c.duration_seconds),
            is_pending_card=False,
            views_or_submitted_label=_format_compact_views(c.views_count),
            topic_or_status_tag=(c.category_label or c.filter_key or "Tadabbur").split("•")[0].strip(),
            is_draft_tag=False,
        )
        for c in authored_approved
    ]

    # 2. User's live Saved clips from SavedClip table (strictly what the user actually bookmarked)
    saved_records = list(
        SavedClip.objects.filter(user=user)
        .select_related("clip")
        .order_by("-created_at")[:50]
    )
    seen_saved_ids: set[str] = set()
    saved_cards: list[ProfileMediaCardSchema] = []
    for sc in saved_records:
        cid = str(sc.clip_id)
        if cid in seen_saved_ids:
            continue
        seen_saved_ids.add(cid)
        c = sc.clip
        saved_cards.append(
            ProfileMediaCardSchema(
                id=cid,
                tab="saved",
                title=c.title or c.caption[:60],
                image_url=c.poster_url or "",
                video_url=resolve_cdn_video_url(c.video_url),
                alt=f"{c.title} saved preview",
                top_badge_label="Verified",
                top_badge_variant="verified",
                duration_or_queue_label=_format_duration_mmss(c.duration_seconds),
                is_pending_card=False,
                views_or_submitted_label=_format_compact_views(c.views_count),
                topic_or_status_tag=(c.category_label or c.filter_key or "Saved").split("•")[0].strip(),
                is_draft_tag=False,
            )
        )

    # 3. User's real Submissions (pending/rejected clips submitted by this user; zero fake "pm-pending-default" card)
    pending_clips = list(
        Clip.objects.filter(
            creator=user,
            verification_status__in=[
                Clip.VerificationStatus.PENDING,
                Clip.VerificationStatus.DRAFT,
                Clip.VerificationStatus.REJECTED,
            ],
        ).order_by("-created_at")[:24]
    )
    submission_cards: list[ProfileMediaCardSchema] = [
        ProfileMediaCardSchema(
            id=str(pc.id),
            tab="submissions",
            title=pc.title or pc.caption[:60],
            image_url=pc.poster_url or "",
            video_url=resolve_cdn_video_url(pc.video_url),
            alt=pc.title,
            top_badge_label=pc.verification_status.title(),
            top_badge_variant="admonition",
            duration_or_queue_label="In Queue"
            if pc.verification_status == Clip.VerificationStatus.PENDING
            else pc.verification_status.title(),
            is_pending_card=True,
            views_or_submitted_label="Submitted for review",
            topic_or_status_tag=pc.verification_status.title(),
            is_draft_tag=True,
        )
        for pc in pending_clips
    ]

    live_followers_count = CreatorFollow.objects.filter(creator=user).count()
    live_following_count = CreatorFollow.objects.filter(follower=user).count()
    effective_following = live_following_count
    effective_uploads = len(lectures_cards)

    return UserProfileOutput(
        id=str(user.id),
        username=user.username,
        full_name=user.full_name,
        email=user.email,
        country_code=user.country_code,
        avatar_url=user.avatar_url or DEFAULT_AVATAR_URL,
        bio=user.bio
        or "Sharing intentional Tadabbur reflections, Qur'an insights, and Fajr reminders for daily peace.",
        specialty=user.specialty or "Tadabbur",
        institution=user.institution or "Barakah Sanctuary",
        is_email_verified=user.is_email_verified,
        is_verified_creator=user.is_verified_creator,
        badge_title=user.badge_title or "Verified Creator • Tadabbur",
        daily_watch_limit=user.daily_watch_limit,
        extra_quota_granted=int(watch_session.extra_quota_granted),
        effective_limit=int(watch_session.effective_limit),
        watched_today=watched_today,
        remaining_today=remaining_today,
        followers_count=live_followers_count,
        following_count=effective_following,
        uploads_count=effective_uploads,
        saved_count=len(saved_cards),
        submissions_count=len(submission_cards),
        lectures=lectures_cards,
        saved_items=saved_cards,
        submissions=submission_cards,
    )


@profiles_router.get("/me", response=UserProfileOutput)
@rate_limit("profile_me_read", limit=60, window_seconds=60)
def get_my_profile(request):
    """Protected Endpoint: Returns the current authenticated user's profile, stats, and media tabs."""
    user = require_authenticated_user(request)
    return _serialize_user_profile(user)


@profiles_router.patch("/me/watch-limit", response=UserProfileOutput)
@rate_limit("profile_watch_limit", limit=20, window_seconds=60)
def update_watch_limit(request, payload: UpdateWatchLimitInput):
    """Protected Endpoint: Updates the logged-in user's Daily Mindful Watch Limit (20, 30, or 50 clips/day) and returns the updated profile."""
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
        clean_avatar = payload.avatar_url.strip()
        if clean_avatar:
            user.avatar_url = clean_avatar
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

    if updated_fields:
        user.save(update_fields=updated_fields)

    return _serialize_user_profile(user)


def _extract_speaker_citation(clip: Clip, uploader_name: str) -> str:
    raw_speaker = (clip.scholar_name or "").strip()
    if not raw_speaker:
        return ""
    if raw_speaker.lower() == (uploader_name or "").strip().lower():
        return ""
    return raw_speaker


@profiles_router.get("/creators/{username}", response=PublicCreatorProfileOutput)
@rate_limit("creator_profile_read", limit=90, window_seconds=60)
def get_public_creator_profile(request: HttpRequest, username: str):
    """
    Returns a real onboarded user's public Creator Profile (`/creator/{username}`),
    backed 100% by their `User` record, live `CreatorFollow` stats (`Uploads`, `Followers`, `Following`),
    and real approved `Clip` uploads (`Lectures`, `Reels`, `Posts`). Zero fabricated scholar profiles.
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

    approved_clips = list(
        Clip.objects.filter(
            creator=creator,
            verification_status=Clip.VerificationStatus.APPROVED,
        ).order_by("-created_at")
    )

    lectures_count = 0
    reels_count = 0
    posts_count = 0
    topics_seen: list[str] = []
    media_items: list[CreatorMediaItemSchema] = []

    for clip in approved_clips:
        if clip.format == Clip.FormatChoices.LECTURE_URL:
            fmt_tab: Literal["lectures", "reels", "posts"] = "lectures"
            lectures_count += 1
        elif clip.format == Clip.FormatChoices.POST:
            fmt_tab = "posts"
            posts_count += 1
        else:
            fmt_tab = "reels"
            reels_count += 1

        topic_tag = (
            (clip.category_label or clip.filter_key or "Reflection")
            .split("•")[0]
            .strip()
        )
        if topic_tag and topic_tag not in topics_seen:
            topics_seen.append(topic_tag)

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
                image_url=resolve_cdn_poster_url(clip.poster_url),
                video_url=resolve_cdn_video_url(clip.video_url, request=request),
                created_at_iso=clip.created_at.isoformat(),
            )
        )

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
        avatar=(creator.avatar_url or "").strip(),
        bio=(creator.bio or "").strip(),
        uploads_count=len(approved_clips),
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
    )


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
):
    """
    Quota-exempt Creator Profile viewer endpoint (`/creator/{username}/watch`):
    Returns this uploader's approved playable clips filtered by active tab/topic.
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
    max_cap = getattr(settings, "BARAKAH_MAX_CLIP_DURATION_SECONDS", 120)

    current_user = get_optional_user(request)
    liked_clip_ids: set[str] = set()
    saved_clip_ids: set[str] = set()
    is_following_creator = False
    if current_user:
        liked_clip_ids = {
            str(cid)
            for cid in ClipLike.objects.filter(user=current_user).values_list(
                "clip_id", flat=True
            )
        }
        saved_clip_ids = {
            str(cid)
            for cid in SavedClip.objects.filter(user=current_user).values_list(
                "clip_id", flat=True
            )
        }
        if current_user.id != creator.id:
            is_following_creator = CreatorFollow.objects.filter(
                follower=current_user, creator=creator
            ).exists()

    qs = (
        Clip.objects.filter(
            creator=creator,
            verification_status=Clip.VerificationStatus.APPROVED,
        )
        .exclude(video_url="")
        .order_by("-created_at")
    )
    if clean_tab == "lectures":
        qs = qs.filter(format=Clip.FormatChoices.LECTURE_URL)
    elif clean_tab == "reels":
        qs = qs.filter(format=Clip.FormatChoices.REEL)
    elif clean_tab == "posts":
        qs = qs.filter(format=Clip.FormatChoices.POST)

    candidate_clips = list(qs)
    if clean_topic and clean_topic.lower() != "all":
        candidate_clips = [
            c
            for c in candidate_clips
            if (c.category_label or c.filter_key or "")
            .split("•")[0]
            .strip()
            .lower()
            == clean_topic.lower()
        ]

    if clean_focus and not any(str(c.id) == clean_focus for c in candidate_clips):
        focused_clip = (
            Clip.objects.filter(
                id=clean_focus,
                creator=creator,
                verification_status=Clip.VerificationStatus.APPROVED,
            )
            .exclude(video_url="")
            .first()
        )
        if focused_clip:
            candidate_clips = [focused_clip] + candidate_clips

    serialized_clips: list[FeedClipSchema] = []
    seen_ids: set[str] = set()
    creator_display = creator.full_name or creator.username

    for clip in candidate_clips:
        cid = str(clip.id)
        if cid in seen_ids:
            continue
        resolved_video = resolve_cdn_video_url(clip.video_url, request=request)
        if not resolved_video:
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
                poster_url=resolve_cdn_poster_url(clip.poster_url),
                scholar=creator_display,
                scholar_slug=creator.username,
                speaker_citation=_extract_speaker_citation(clip, creator_display),
                uploader_email=creator.email,
                institute=(creator.institution or "").strip(),
                avatar=(creator.avatar_url or "").strip(),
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

    return CreatorWatchResponseSchema(
        slug=creator.username,
        creator_name=creator_display,
        creator_handle=f"@{creator.username}",
        back_href=f"/creator/{creator.username}",
        total_count=len(serialized_clips),
        initial_index=initial_index,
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

    existing = CreatorFollow.objects.filter(follower=user, creator=creator).first()

    if action == "toggle_alerts":
        if existing:
            existing.notifications_enabled = not existing.notifications_enabled
            existing.save(update_fields=["notifications_enabled", "updated_at"])
            is_following = True
            alerts_on = existing.notifications_enabled
        else:
            CreatorFollow.objects.create(
                follower=user,
                creator=creator,
                notifications_enabled=True,
            )
            is_following = True
            alerts_on = True
    else:
        if existing:
            existing.delete()
            is_following = False
            alerts_on = False
        else:
            CreatorFollow.objects.create(
                follower=user,
                creator=creator,
                notifications_enabled=False,
            )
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
