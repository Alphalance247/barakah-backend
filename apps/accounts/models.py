"""
Custom User, PasswordResetToken, and CreatorFollow models for Barakah.
Supports Email authentication, Country/Region from onboarding,
Scholar verification badges, and configurable Daily Mindful Watch Limits (30/50/75).
"""
import uuid
from django.contrib.auth.models import AbstractUser
from django.db import models
from apps.common.models import TimeStampedUUIDModel


class User(AbstractUser):
    """Barakah user & verified scholar/creator identity model."""

    class Role(models.TextChoices):
        USER = "USER", "Community Member"
        SCHOLAR = "SCHOLAR", "Verified Scholar / Creator"
        MODERATOR = "MODERATOR", "Sanctuary Moderator"

    class DailyLimitChoices(models.IntegerChoices):
        THIRTY = 30, "30 clips / day"
        FIFTY = 50, "50 clips / day"
        SEVENTY_FIVE = 75, "75 clips / day"

    class TrustLevel(models.TextChoices):
        RESTRICTED = "RESTRICTED", "Restricted (human review required)"
        NEW = "NEW", "New member"
        TRUSTED = "TRUSTED", "Trusted contributor"
        SUSPENDED = "SUSPENDED", "Suspended from uploading"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(unique=True, db_index=True)
    full_name = models.CharField(max_length=150)
    country_code = models.CharField(max_length=10, default="US")
    avatar_url = models.CharField(max_length=1000, blank=True, default="")
    bio = models.TextField(max_length=320, blank=True, default="")

    # Optional demographic fields (editable later in profile)
    age_group = models.CharField(max_length=32, blank=True, default="")
    gender = models.CharField(max_length=24, blank=True, default="")

    # Role & Scholarly Verification Metadata (used on Public Creator Profile)
    role = models.CharField(
        max_length=20,
        choices=Role.choices,
        default=Role.USER,
        db_index=True,
    )
    is_verified_creator = models.BooleanField(default=False, db_index=True)
    badge_title = models.CharField(
        max_length=80,
        blank=True,
        default="",
    )
    specialty = models.CharField(max_length=80, blank=True, default="Tadabbur")
    institution = models.CharField(max_length=140, blank=True, default="")

    # Internal Upload Trust & Moderation Counters (never shown as a public badge)
    trust_level = models.CharField(
        max_length=20,
        choices=TrustLevel.choices,
        default=TrustLevel.NEW,
        db_index=True,
    )
    approved_uploads = models.PositiveIntegerField(default=0)

    # Mindful Consumption Preferences
    daily_watch_limit = models.PositiveSmallIntegerField(
        choices=DailyLimitChoices.choices,
        default=DailyLimitChoices.THIRTY,
    )
    is_email_verified = models.BooleanField(
        default=False,
        db_index=True,
        help_text="True once the user verifies their email with the 6-digit code.",
    )
    google_sub = models.CharField(
        max_length=255,
        blank=True,
        default="",
        db_index=True,
        help_text="Verified Google OAuth subject identifier (`sub`) when linked with Continue with Google.",
    )
    onboarding_completed = models.BooleanField(default=False)
    selected_topic_slugs = models.JSONField(default=list, blank=True)
    notifications_enabled = models.BooleanField(default=False)
    token_version = models.PositiveIntegerField(
        default=1,
        help_text="Incremented on logout and password reset to immediately revoke all previously issued JWTs.",
    )

    # Cached counters for fast profile rendering
    followers_count = models.PositiveIntegerField(default=0)
    following_count = models.PositiveIntegerField(default=0)
    uploads_count = models.PositiveIntegerField(default=0)
    barakah_views_count = models.PositiveBigIntegerField(default=0)

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["username", "full_name"]

    def __str__(self) -> str:
        return f"{self.full_name} (@{self.username})"


class EmailVerificationCode(TimeStampedUUIDModel):
    """
    Stores 6-digit OTP codes for new-user Email Verification and Password Reset.
    Inspectable in the Django Admin Dashboard for easy local testing.
    """

    class Purpose(models.TextChoices):
        SIGNUP_VERIFY = "SIGNUP_VERIFY", "New User Email Verification"
        PASSWORD_RESET = "PASSWORD_RESET", "Forgot Password Reset"

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="verification_codes",
    )
    code = models.CharField(max_length=6, db_index=True)
    purpose = models.CharField(
        max_length=20,
        choices=Purpose.choices,
        default=Purpose.SIGNUP_VERIFY,
    )
    is_used = models.BooleanField(default=False)
    attempts = models.PositiveSmallIntegerField(default=0)
    expires_at = models.DateTimeField()

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        status = "Used" if self.is_used else "Active"
        return f"[{self.purpose}] {self.user.email} ({status})"


class PasswordResetRequest(TimeStampedUUIDModel):
    """Stores password reset tokens requested via /forgot-password (inspectable in Django Admin)."""

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="password_reset_requests",
    )
    reset_token = models.CharField(max_length=64, unique=True, db_index=True)
    is_used = models.BooleanField(default=False)
    attempts = models.PositiveSmallIntegerField(default=0)
    expires_at = models.DateTimeField()

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        status = "Used" if self.is_used else "Active"
        return f"Reset for {self.user.email} ({status})"


class CreatorFollow(TimeStampedUUIDModel):
    """Tracks follower -> creator relationships and lecture notification bell opt-in."""

    follower = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="following_relations",
    )
    creator = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="follower_relations",
    )
    notifications_enabled = models.BooleanField(
        default=False,
        help_text="Whether the user enabled the lecture notification bell for this scholar.",
    )

    class Meta:
        unique_together = ("follower", "creator")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"@{self.follower.username} -> @{self.creator.username}"
