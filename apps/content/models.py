"""
Models for Topic, Clip (Reels, Posts, Lectures), and ClipMediaAsset.
Enforces the 180-second (3-minute) clip duration rule and Automated Sacred Verification workflow.
"""
from django.conf import settings
from django.db import models
from apps.common.models import TimeStampedUUIDModel
from apps.common.validators import validate_clip_duration, validate_upload_file_size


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


class UploadedMedia(TimeStampedUUIDModel):
    """
    Tracks ownership and quarantine lifecycle of every uploaded video/image file.
    Files stay in private quarantine storage until moderation approves and publishes them.
    """

    class MediaType(models.TextChoices):
        IMAGE = "image", "Image"
        VIDEO = "video", "Video"

    class Status(models.TextChoices):
        UPLOADED = "UPLOADED", "Uploaded to quarantine"
        ATTACHED = "ATTACHED", "Attached to submission"
        PUBLISHED = "PUBLISHED", "Published to public storage"
        PURGED = "PURGED", "Purged"

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="uploaded_media",
    )
    storage_key = models.CharField(max_length=500, unique=True)
    public_key = models.CharField(max_length=500, blank=True, default="")
    media_type = models.CharField(
        max_length=12,
        choices=MediaType.choices,
        default=MediaType.VIDEO,
    )
    mime = models.CharField(max_length=100, blank=True, default="")
    size_bytes = models.PositiveBigIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True, default="", db_index=True)
    duration_ms = models.PositiveIntegerField(null=True, blank=True)
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.UPLOADED,
        db_index=True,
    )

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.media_type} ({self.status}) — {self.storage_key}"


class ClipQuerySet(models.QuerySet):
    def alive(self):
        """Clips the creator has not deleted."""
        return self.filter(deleted_at__isnull=True)

    def deleted(self):
        return self.filter(deleted_at__isnull=False)


class AliveClipManager(models.Manager):
    """
    Default manager. Excludes creator-deleted clips.

    This is the default on purpose. Clips are read in ~70 places across the feed,
    library, profile, search and interaction endpoints; relying on each of those
    to remember a filter would mean one oversight leaks content a user asked us
    to remove. Making the safe behaviour automatic inverts that: code that needs
    deleted clips has to say so explicitly, via `Clip.all_objects`.
    """

    def get_queryset(self):
        return ClipQuerySet(self.model, using=self._db).filter(deleted_at__isnull=True)


class AllClipsManager(models.Manager):
    """Every clip, deleted ones included. For moderation, admin and purge jobs."""

    def get_queryset(self):
        return ClipQuerySet(self.model, using=self._db)


class Clip(TimeStampedUUIDModel):
    """
    A short vertical Reel (<= 180s), Photo Post, or Lecture URL submitted to Barakah.
    Must pass verification (APPROVED) before appearing on public Explore/Library feeds.
    """

    class FormatChoices(models.TextChoices):
        REEL = "REEL", "Vertical Reel (<= 180s)"
        POST = "POST", "Photo / Carousel Post"
        LECTURE_URL = "LECTURE_URL", "Verified Lecture URL"

    class VerificationStatus(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        PROCESSING = "PROCESSING", "Checking upload"
        PENDING = "PENDING", "Pending review"
        NEEDS_REVIEW = "NEEDS_REVIEW", "Under human review"
        AUTO_REJECTED = "AUTO_REJECTED", "Possible problem (pending confirmation)"
        APPROVED = "APPROVED", "Approved & Live"
        REJECTED = "REJECTED", "Not approved"
        HIDDEN_PENDING_REVIEW = "HIDDEN_PENDING_REVIEW", "Hidden pending report review"
        REMOVED = "REMOVED", "Removed"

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

    # Media & Duration (180s max enforced on Reels) — FileFields upload straight to S3 / CloudFront
    video_file = models.FileField(
        upload_to="videos/%Y/%m/",
        validators=[validate_upload_file_size],
        blank=True,
        null=True,
        help_text="Upload a video directly to S3 (served via CloudFront). Automatically syncs video_url.",
    )
    poster_image = models.ImageField(
        upload_to="posters/%Y/%m/",
        validators=[validate_upload_file_size],
        blank=True,
        null=True,
        help_text="Optional cover/thumbnail image uploaded directly to S3 (served via CloudFront).",
    )
    video_url = models.URLField(max_length=500, blank=True, default="")
    hls_manifest_url = models.URLField(
        max_length=500,
        blank=True,
        default="",
        help_text="Adaptive multi-bitrate HLS master.m3u8 URL (480p/720p/1080p) served via CloudFront/S3.",
    )
    poster_url = models.URLField(max_length=500, blank=True, default="")
    thumbnail_url = models.URLField(
        max_length=500,
        blank=True,
        default="",
        help_text="Lightweight 480px WebP grid thumbnail (~20 KB) for fast Library/Saved/Profile scrolling.",
    )
    lecture_source_url = models.URLField(max_length=500, blank=True, default="")
    duration_seconds = models.PositiveSmallIntegerField(
        default=60,
        validators=[validate_clip_duration],
        help_text="Strictly capped at 180 seconds (03:00) for vertical feed Reels.",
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
    scholar_name = models.CharField(max_length=150, blank=True, default="")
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

    # Verification State Machine & R-1/R-2/R-3 Feedback Fields
    verification_status = models.CharField(
        max_length=24,
        choices=VerificationStatus.choices,
        default=VerificationStatus.PROCESSING,
        db_index=True,
    )
    verification_step = models.CharField(max_length=32, blank=True, default="")
    step_started_at = models.DateTimeField(null=True, blank=True)
    rejection_code = models.CharField(max_length=32, blank=True, default="")
    rejection_part = models.CharField(max_length=20, blank=True, default="")
    rejection_media_index = models.PositiveSmallIntegerField(null=True, blank=True)
    rejection_at_ms = models.PositiveIntegerField(null=True, blank=True)
    rejection_note = models.CharField(max_length=200, blank=True, default="")
    rejection_final = models.BooleanField(default=False)
    rejection_final_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True, default="")
    verified_at = models.DateTimeField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)

    # Engagement Counters
    views_count = models.PositiveIntegerField(default=0)
    likes_count = models.PositiveIntegerField(default=0)
    comments_count = models.PositiveIntegerField(default=0)
    saves_count = models.PositiveIntegerField(default=0)
    reshares_count = models.PositiveIntegerField(default=0)

    # Creator-initiated soft delete. Deliberately separate from
    # `verification_status`: a clip the uploader removed may still be mid-review,
    # and the review has to be able to conclude. Keeping the two orthogonal means
    # deleting never erases a moderation outcome.
    deleted_at = models.DateTimeField(null=True, blank=True, db_index=True)

    # `objects` hides deleted clips so no feed, profile, library or search can
    # serve one by accident. Moderation, the admin and the purge job use
    # `all_objects`, which sees everything.
    objects = AliveClipManager()
    all_objects = AllClipsManager()

    class Meta:
        ordering = ["-created_at"]
        # FK traversal (e.g. saved_clip.clip) must resolve even for a deleted
        # clip, so the base manager stays unfiltered.
        base_manager_name = "all_objects"
        verbose_name = "Library Clip & Submission"
        verbose_name_plural = "Library Catalog (Popular & Short Clips)"
        indexes = [
            models.Index(fields=["verification_status", "created_at"]),
            models.Index(
                fields=["verification_status", "format", "-created_at"],
                name="clip_status_fmt_created_idx",
            ),
            models.Index(
                fields=["creator", "verification_status", "-created_at"],
                name="clip_creator_status_crt_idx",
            ),
            models.Index(
                fields=["verification_status", "is_popular_this_week", "-saves_count", "-views_count"],
                name="clip_popular_week_idx",
            ),
        ]

    @property
    def resolved_video_url(self) -> str:
        """Prefers the S3/CloudFront `video_file.url` directly over any legacy `video_url` string."""
        if self.video_file:
            try:
                return self.video_file.url
            except Exception:
                pass
        return (self.video_url or "").strip()

    @property
    def resolved_hls_url(self) -> str:
        """Returns the adaptive multi-bitrate HLS master.m3u8 URL when packaged."""
        return (self.hls_manifest_url or "").strip()

    @property
    def resolved_poster_url(self) -> str:
        """Prefers the S3/CloudFront `poster_image.url` and drops expired mockup URLs."""
        if self.poster_image:
            try:
                return self.poster_image.url
            except Exception:
                pass
        raw = (self.poster_url or "").strip()
        if "lh3.googleusercontent.com/aida-public" in raw:
            return ""
        return raw

    @property
    def resolved_thumbnail_url(self) -> str:
        """Prefers lightweight 480px WebP thumbnail for grids, falling back to HD poster."""
        raw = (self.thumbnail_url or "").strip()
        if raw and "lh3.googleusercontent.com/aida-public" not in raw:
            return raw
        return self.resolved_poster_url

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        sync_fields: list[str] = []
        if self.video_file:
            try:
                f_url = self.video_file.url
                if f_url and self.video_url != f_url:
                    self.video_url = f_url
                    sync_fields.append("video_url")
            except Exception:
                pass
        if self.poster_image:
            try:
                p_url = self.poster_image.url
                if p_url and self.poster_url != p_url:
                    self.poster_url = p_url
                    sync_fields.append("poster_url")
            except Exception:
                pass
        if sync_fields:
            # all_objects: a clip syncing its own derived URLs must still find
            # itself after the creator has deleted it.
            Clip.all_objects.filter(pk=self.pk).update(
                **{field: getattr(self, field) for field in sync_fields}
            )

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
    file = models.FileField(
        upload_to="uploads/clips/%Y/%m/",
        validators=[validate_upload_file_size],
        blank=True,
        null=True,
    )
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


class ClipUploadAttachment(TimeStampedUUIDModel):
    """Ordered link between a Clip submission and one or more quarantined UploadedMedia files."""

    clip = models.ForeignKey(
        Clip,
        on_delete=models.CASCADE,
        related_name="upload_attachments",
    )
    media = models.ForeignKey(
        UploadedMedia,
        on_delete=models.CASCADE,
        related_name="clip_attachments",
    )
    order_index = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["order_index", "created_at"]
        unique_together = ("clip", "media")
