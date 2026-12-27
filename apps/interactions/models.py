"""
Models for ClipLike, Comment (with Pinned by Speaker & threaded replies),
CommentReport, Collection (with Fajr/Maghrib reminder scheduling), and SavedClip.
"""
from django.conf import settings
from django.db import models
from apps.common.models import TimeStampedUUIDModel
from apps.content.models import Clip


class ClipLike(TimeStampedUUIDModel):
    """Records a user liking a vertical Reel or Post."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="clip_likes",
    )
    clip = models.ForeignKey(
        Clip,
        on_delete=models.CASCADE,
        related_name="likes",
    )

    class Meta:
        unique_together = ("user", "clip")


class ClipReshare(TimeStampedUUIDModel):
    """Records a user resharing a clip so reshare and un-reshare stay server-accurate."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="clip_reshares",
    )
    clip = models.ForeignKey(
        Clip,
        on_delete=models.CASCADE,
        related_name="reshares",
    )

    class Meta:
        unique_together = ("user", "clip")


class Comment(TimeStampedUUIDModel):
    """
    Respectful Tadabbur comment on a clip (max 280 chars).
    Supports pinned speaker prompts and 1-level threaded replies.
    """

    clip = models.ForeignKey(
        Clip,
        on_delete=models.CASCADE,
        related_name="comments",
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="comments",
    )
    parent = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="replies",
    )
    text = models.CharField(max_length=280)
    is_pinned = models.BooleanField(
        default=False,
        help_text="Pinned by Speaker at the top of the Comments Sheet.",
    )
    likes_count = models.PositiveIntegerField(default=0)
    is_hidden_by_moderation = models.BooleanField(default=False)

    class Meta:
        ordering = ["-is_pinned", "-created_at"]

    def __str__(self) -> str:
        return f"@{self.author.username}: {self.text[:40]}"


class CommentLike(TimeStampedUUIDModel):
    """Records a user liking an individual Tadabbur comment or reply."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="comment_likes",
    )
    comment = models.ForeignKey(
        Comment,
        on_delete=models.CASCADE,
        related_name="liked_by",
    )

    class Meta:
        unique_together = ("user", "comment")


class CommentReport(TimeStampedUUIDModel):
    """Moderation report submitted when a user flags a comment."""

    comment = models.ForeignKey(
        Comment,
        on_delete=models.CASCADE,
        related_name="reports",
    )
    reporter = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="submitted_reports",
    )
    reason = models.CharField(max_length=200, default="Inappropriate or disrespectful")
    resolved = models.BooleanField(default=False)


class Collection(TimeStampedUUIDModel):
    """
    Private named folder in /saved (e.g. 'Jannah Reminders', 'Quran Reflections', 'Duas for Peace').
    Supports optional daily reflection reminder scheduling (e.g. 'Daily 05:45 AM').
    """

    class CategoryChoices(models.TextChoices):
        COLLECTIONS = "collections", "Collections"
        REMINDERS = "reminders", "Reminders"
        SERIES = "series", "Series"
        DUAS = "duas", "Duas"

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="collections",
    )
    title = models.CharField(max_length=120)
    category = models.CharField(
        max_length=20,
        choices=CategoryChoices.choices,
        default=CategoryChoices.COLLECTIONS,
    )
    is_private = models.BooleanField(default=True)
    reminder_enabled = models.BooleanField(default=False)
    reminder_label = models.CharField(
        max_length=60,
        blank=True,
        default="",
        help_text="e.g. 'Daily 8:00 PM' or 'Fajr Reflection • 05:45 AM'",
    )
    clips_count = models.PositiveIntegerField(default=0)
    top_badge_icon = models.CharField(max_length=40, default="alarm")
    top_badge_filled = models.BooleanField(default=False)
    bottom_text = models.CharField(max_length=80, blank=True, default="Updated recently")
    bottom_icon = models.CharField(max_length=40, blank=True, default="")
    bottom_color_class = models.CharField(
        max_length=80,
        blank=True,
        default="text-on-surface-variant",
    )
    thumbnails = models.JSONField(
        default=list,
        blank=True,
        help_text="4 thumbnail image URLs for the 2x2 collection preview grid.",
    )

    class Meta:
        ordering = ["-updated_at"]

    def __str__(self) -> str:
        return f"{self.title} ({self.clips_count} clips)"


class SavedClip(TimeStampedUUIDModel):
    """Associates a bookmarked Clip with a User and an optional Collection folder."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="saved_clips",
    )
    clip = models.ForeignKey(
        Clip,
        on_delete=models.CASCADE,
        related_name="saved_by",
    )
    collection = models.ForeignKey(
        Collection,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="saved_items",
    )

    class Meta:
        unique_together = ("user", "clip", "collection")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "-created_at"], name="saved_user_created_idx"),
            models.Index(
                fields=["user", "collection", "-created_at"],
                name="saved_user_col_created_idx",
            ),
        ]
