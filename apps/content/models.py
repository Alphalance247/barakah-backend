"""
Models for Topic, Clip (Reels, Posts, Lectures), and ClipMediaAsset.
Enforces the 90-second clip duration rule and Automated Sacred Verification workflow.
"""
from django.conf import settings
from django.db import models
from apps.common.models import TimeStampedUUIDModel
from apps.common.validators import validate_clip_duration


class Topic(TimeStampedUUIDModel):
    """Curated Islamic learning topics (e.g., Quran & Tafsir, Prayer, Seerah, Character)."""

    slug = models.SlugField(max_length=50, unique=True, db_index=True)
    name = models.CharField(max_length=100)
    icon_name = models.CharField(max_length=60, default="menu_book")
    clips_count = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["name"]
        verbose_name = "Library Topic"
        verbose_name_plural = "Library Topics"

    def __str__(self) -> str:
        return self.name


class Clip(TimeStampedUUIDModel):
    """
    A short vertical Reel (<= 90s), Photo Post, or Lecture URL submitted to Barakah.
    Must pass Sacred Verification (APPROVED) before appearing on public Explore/Library feeds.
    """

    class FormatChoices(models.TextChoices):
        REEL = "REEL", "Vertical Reel (<= 90s)"
        POST = "POST", "Photo / Carousel Post"
        LECTURE_URL = "LECTURE_URL", "Verified Lecture URL"

    class VerificationStatus(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        PENDING = "PENDING", "Pending Sacred Verification"
        APPROVED = "APPROVED", "Approved & Verified"
        REJECTED = "REJECTED", "Rejected"

    creator = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="clips",
    )
    format = models.CharField(
        max_length=20,
        choices=FormatChoices.choices,
        default=FormatChoices.REEL,
        db_index=True,
    )
    aspect_ratio = models.CharField(max_length=10, default="9:16")
    title = models.CharField(max_length=200, blank=True, default="")
    caption = models.TextField(max_length=1000)

    # Media & Duration (90s max enforced on Reels)
    video_url = models.URLField(max_length=500, blank=True, default="")
    poster_url = models.URLField(max_length=500, blank=True, default="")
    lecture_source_url = models.URLField(max_length=500, blank=True, default="")
    duration_seconds = models.PositiveSmallIntegerField(
        default=60,
        validators=[validate_clip_duration],
        help_text="Strictly capped at 90 seconds (1m 30s) for vertical feed Reels.",
    )

    # Islamic Context & References (Step 2 of Upload Flow & Library Discovery)
    topics = models.ManyToManyField(Topic, related_name="clips", blank=True)
    filter_key = models.CharField(
        max_length=40,
        default="quran",
        db_index=True,
        help_text="Primary library filter key: quran, prayer, duas, akhlaq, seerah, tazkiyah, family, fiqh.",
    )
    category_label = models.CharField(
        max_length=80,
        blank=True,
        default="Spiritual Growth",
        help_text="Subtitle badge displayed on Library cards, e.g. 'Prayer • Focus' or 'Daily Sunnah'.",
    )
    is_popular_this_week = models.BooleanField(
        default=False,
        db_index=True,
        help_text="Featured in the Library 'Popular this week' horizontal carousel.",
    )
    topic_tags = models.JSONField(default=list, blank=True)
    scholar_name = models.CharField(max_length=150)
    institute_name = models.CharField(max_length=150, blank=True, default="")
    quran_reference = models.CharField(max_length=140, blank=True, default="")
    arabic_ayah = models.CharField(max_length=300, blank=True, default="")
    audio_track = models.CharField(max_length=200, blank=True, default="")
    location_name = models.CharField(max_length=160, blank=True, default="")

    # Mindful Feed Preferences (Step 2 Toggles)
    allow_tadabbur = models.BooleanField(
        default=True,
        help_text="Allow community Tadabbur reflections (comments).",
    )
    share_global_explore = models.BooleanField(
        default=True,
        help_text="Circulate to global Explore feed once verified.",
    )
    ai_audio_transcription = models.BooleanField(
        default=True,
        help_text="Generate verified English & Arabic subtitles.",
    )

    # Sacred Verification State Machine
    verification_status = models.CharField(
        max_length=20,
        choices=VerificationStatus.choices,
        default=VerificationStatus.PENDING,
        db_index=True,
    )
    rejection_reason = models.TextField(blank=True, default="")
    verified_at = models.DateTimeField(null=True, blank=True)

    # Engagement Counters
    views_count = models.PositiveIntegerField(default=0)
    likes_count = models.PositiveIntegerField(default=0)
    comments_count = models.PositiveIntegerField(default=0)
    saves_count = models.PositiveIntegerField(default=0)
    reshares_count = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Library Clip & Submission"
        verbose_name_plural = "Library Catalog (Popular & Short Clips)"

    def __str__(self) -> str:
        return f"[{self.verification_status}] {self.title or self.caption[:40]} — {self.scholar_name}"


class ClipMediaAsset(TimeStampedUUIDModel):
    """Individual uploaded photo or video file attached during Step 1 (Media Picker)."""

    class MediaType(models.TextChoices):
        IMAGE = "image", "Photo"
        VIDEO = "video", "Video Clip"

    clip = models.ForeignKey(
        Clip,
        on_delete=models.CASCADE,
        related_name="media_assets",
    )
    file = models.FileField(upload_to="uploads/clips/%Y/%m/", blank=True, null=True)
    external_url = models.URLField(max_length=500, blank=True, default="")
    media_type = models.CharField(
        max_length=12,
        choices=MediaType.choices,
        default=MediaType.VIDEO,
    )
    duration_formatted = models.CharField(max_length=16, blank=True, default="00:00")
    order_index = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["order_index", "created_at"]
