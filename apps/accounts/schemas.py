"""Pydantic schemas for Authentication, Onboarding, Forgot Password, User Profile, and Public Creator Profile."""
from typing import Literal
from ninja import Schema
from pydantic import EmailStr, Field


class SignUpInput(Schema):
    full_name: str = Field(..., min_length=2, max_length=150)
    email: EmailStr
    password: str = Field(..., min_length=8)
    country: str = Field(default="US", max_length=10)


class LoginInput(Schema):
    email: EmailStr
    password: str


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
    is_email_verified: bool
    onboarding_completed: bool
    selected_topic_slugs: list[str]
    daily_watch_limit: int


class AuthSuccessOutput(Schema):
    status: str
    next_step: str
    access_token: str
    verification_code_preview: str | None = None
    user: AuthUserPayload


class UpdateWatchLimitInput(Schema):
    daily_watch_limit: Literal[20, 30, 50]


class UpdateProfileInput(Schema):
    full_name: str | None = None
    bio: str | None = Field(default=None, max_length=320)


class UserProfileOutput(Schema):
    username: str
    full_name: str
    email: str
    country_code: str
    avatar_url: str
    bio: str
    is_email_verified: bool = True
    is_verified_creator: bool
    badge_title: str
    daily_watch_limit: int
    watched_today: int
    remaining_today: int
    followers_count: int
    following_count: int
    uploads_count: int


class PublicCreatorProfileOutput(Schema):
    slug: str
    name: str
    handle: str
    badge_title: str
    specialty: str
    institution: str
    avatar: str
    bio: str
    followers: str
    lectures_count: int
    barakah_views: str
    is_following: bool
    alerts_on: bool
