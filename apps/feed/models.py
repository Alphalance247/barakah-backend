"""
DailyWatchSession model tracking a user's finite daily consumption quota.
Resets every Fajr prayer cycle and triggers the 'All Caught Up' screen when reached.
"""
from django.conf import settings
from django.db import models
from django.utils import timezone
from apps.common.models import TimeStampedUUIDModel
from apps.content.models import Clip


class DailyWatchSession(TimeStampedUUIDModel):
    """Tracks how many clips a user has watched during today's Fajr-to-Fajr cycle."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="watch_sessions",
    )
    fajr_cycle_date = models.DateField(default=timezone.localdate, db_index=True)
    session_deck_ids = models.JSONField(
        default=list,
        blank=True,
        help_text="Ordered list of clip UUIDs in today's Daily Deck (grows when limit increases or +10 is unlocked).",
    )
    watched_slot_indices = models.JSONField(
        default=list,
        blank=True,
        help_text="0-based deck slot indices completed today (each slot counts at most once, so scrolling back never double-counts).",
    )
    carried_watched_count = models.PositiveSmallIntegerField(
        default=0,
        help_text="Clips already watched earlier today before pull-to-refresh rotated the remaining deck.",
    )
    watched_clip_ids = models.JSONField(default=list, blank=True)
    watched_count = models.PositiveSmallIntegerField(default=0)
    extra_quota_granted = models.PositiveSmallIntegerField(
        default=0,
        help_text="Extra clips unlocked if user tapped 'Watch 10 more clips today'.",
    )

    class Meta:
        unique_together = ("user", "fajr_cycle_date")
        ordering = ["-fajr_cycle_date"]
        verbose_name = "Daily Fajr Watch Session"
        verbose_name_plural = "Daily Fajr Watch Sessions"

    @property
    def effective_limit(self) -> int:
        return int(self.user.daily_watch_limit) + int(self.extra_quota_granted)

    @property
    def is_caught_up(self) -> bool:
        return self.watched_count >= self.effective_limit


class UserSearchSignal(TimeStampedUUIDModel):
    """
    Lightweight record of a user's recent Library searches & topic filter taps.
    Feeds directly into the personalized Home Feed ranking engine (rolling 30-day window).
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="search_signals",
    )
    query = models.CharField(max_length=120, blank=True, default="", db_index=True)
    topic_filter = models.CharField(max_length=40, blank=True, default="", db_index=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "-created_at"]),
        ]
        verbose_name = "User Search Signal"
        verbose_name_plural = "User Search Signals"


class HomeFeedReel(Clip):
    """
    Proxy model exposing the Home Feed vertical Reels directly inside the
    'Finite Daily Feed & Fajr Quota' section of the Django Admin Dashboard.
    """

    class Meta:
        proxy = True
        verbose_name = "Home Feed Reel"
        verbose_name_plural = "Home Feed Reels (Explore & Following)"
