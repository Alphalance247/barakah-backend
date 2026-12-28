"""Pydantic schemas for Authentication, Onboarding, Forgot Password, User Profile, and Public Creator Profile."""
from typing import Literal
from ninja import Schema
from pydantic import EmailStr, Field
from apps.feed.schemas import FeedClipSchema


class SignUpInput(Schema):
    full_name: str = Field(..., min_length=2, max_length=150)
    email: EmailStr
    password: str = Field(..., min_length=8)
    country: str = Field(default="US", max_length=10)


class LoginInput(Schema):
    email: EmailStr
    password: str


class GoogleAuthInput(Schema):
    code: str = Field(..., min_length=4, max_length=2048)
    code_verifier: str = Field(..., min_length=43, max_length=128)
    redirect_uri: str = Field(..., min_length=10, max_length=500)
    country: str = Field(default="", max_length=10)


class GoogleConfigOutput(Schema):
    enabled: bool
    client_id: str = ""


class ForgotPasswordInput(Schema):
    email: EmailStr


class VerifyEmailCodeInput(Schema):
    email: EmailStr | None = None
    code: str = Field(..., min_length=6, max_length=6)


class ResendVerificationInput(Schema):
    email: EmailStr | None = None
    purpose: Literal["SIGNUP_VERIFY", "PASSWORD_RESET"] = "SIGNUP_VERIFY"


class ResetPasswordConfirmInput(Schema):
    email: EmailStr
    code: str = Field(..., min_length=6, max_length=64)
    new_password: str = Field(..., min_length=8)


class OnboardingTopicsInput(Schema):
    topic_slugs: list[str] = Field(..., min_length=3)


class AuthUserPayload(Schema):
    id: str
    username: str
    full_name: str
    email: str
    country_code: str
    avatar_url: str = ""
    bio: str = ""
    badge_title: str = ""
    specialty: str = "Tadabbur"
    institution: str = ""
    is_email_verified: bool
    is_staff: bool = False
    role: str = "USER"
    onboarding_completed: bool
    selected_topic_slugs: list[str]
    daily_watch_limit: int
    notifications_enabled: bool = False


class AuthSuccessOutput(Schema):
    status: str
    next_step: str
    access_token: str = ""
    user: AuthUserPayload


class UpdateWatchLimitInput(Schema):
    daily_watch_limit: Literal[30, 50, 75]


class UpdateProfileInput(Schema):
    full_name: str | None = None
    username: str | None = None
    bio: str | None = Field(default=None, max_length=320)
    avatar_url: str | None = None
    specialty: str | None = None
    institution: str | None = None
    badge_title: str | None = None
    country_code: str | None = None
    notifications_enabled: bool | None = None


class DeleteAccountInput(Schema):
    password: str = Field(..., min_length=1, max_length=256)
    confirm_text: str = Field(..., min_length=1, max_length=64)
    reason: str = Field(default="", max_length=200)


class ProfileMediaCardSchema(Schema):
    id: str
    tab: Literal["lectures", "saved", "submissions"]
    title: str
    image_url: str = ""
    video_url: str = ""
    alt: str = ""
    top_badge_label: str = "Verified"
    top_badge_variant: Literal["verified", "admonition"] = "verified"
    duration_or_queue_label: str = "01:30"
    is_pending_card: bool = False
    views_or_submitted_label: str = "1.2k"
    topic_or_status_tag: str = "Tadabbur"
    is_draft_tag: bool = False
    verification_status: str = ""
    rejection_code: str = ""
    rejection_final: bool = False


class UserProfileOutput(Schema):
    id: str
    username: str
    full_name: str
    email: str
    country_code: str
    avatar_url: str
    bio: str
    specialty: str
    institution: str
    is_email_verified: bool = True
    is_verified_creator: bool
    role: str = "USER"
    is_staff: bool = False
    notifications_enabled: bool = False
    badge_title: str
    daily_watch_limit: int
    extra_quota_granted: int = 0
    effective_limit: int = 20
    watched_today: int
    remaining_today: int
    followers_count: int
    following_count: int
    uploads_count: int
    saved_count: int
    submissions_count: int
    lectures: list[ProfileMediaCardSchema]
    saved_items: list[ProfileMediaCardSchema]
    submissions: list[ProfileMediaCardSchema]
    lectures_has_more: bool = False
    saved_has_more: bool = False
    submissions_has_more: bool = False


class ProfileMediaPageSchema(Schema):
    tab: Literal["lectures", "saved", "submissions"]
    items: list[ProfileMediaCardSchema] = []
    offset: int = 0
    limit: int = 5
    total_count: int = 0
    has_more: bool = False
    next_offset: int | None = None


class CreatorMediaItemSchema(Schema):
    id: str
    format_tab: Literal["lectures", "reels", "posts"]
    topic_tag: str
    title: str
    caption: str
    speaker_citation: str = ""
    duration: str
    duration_seconds: int = 0
    views: str
    views_count: int = 0
    likes_count: int = 0
    image_url: str = ""
    video_url: str = ""
    created_at_iso: str


class PublicCreatorProfileOutput(Schema):
    slug: str
    name: str
    handle: str
    badge_title: str
    is_verified_creator: bool = False
    is_self: bool = False
    specialty: str = ""
    institution: str = ""
    avatar: str = ""
    bio: str = ""
    uploads_count: int = 0
    followers: str = "0"
    followers_count: int = 0
    following: str = "0"
    following_count: int = 0
    lectures_count: int = 0
    reels_count: int = 0
    posts_count: int = 0
    topics: list[str] = []
    is_following: bool = False
    alerts_on: bool = False
    items: list[CreatorMediaItemSchema] = []
    total_filtered_count: int = 0
    has_more: bool = False
    next_offset: int | None = None


class CreatorWatchResponseSchema(Schema):
    slug: str
    creator_name: str
    creator_handle: str
    back_href: str
    total_count: int
    initial_index: int = 0
    cursor: int = 0
    next_cursor: int | None = None
    has_more: bool = False
    clips: list[FeedClipSchema]
