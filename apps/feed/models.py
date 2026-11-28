"""
DailyWatchSession model tracking a user's finite daily consumption quota.
Resets every Fajr prayer cycle and triggers the 'All Caught Up' screen when reached.
"""
from django.conf import settings
from django.db import models
from django.utils import timezone
from apps.common.models import TimeStampedUUIDModel


class DailyWatchSession(TimeStampedUUIDModel):
    """Tracks how many clips a user has watched during today's Fajr-to-Fajr cycle."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="watch_sessions",
    )
    fajr_cycle_date = models.DateField(default=timezone.localdate, db_index=True)
    watched_clip_ids = models.JSONField(default=list, blank=True)
    watched_count = models.PositiveSmallIntegerField(default=0)
    extra_quota_granted = models.PositiveSmallIntegerField(
        default=0,
        help_text="Extra clips unlocked if user tapped 'Watch 10 more clips today'.",
    )

    class Meta:
        unique_together = ("user", "fajr_cycle_date")
        ordering = ["-fajr_cycle_date"]

    @property
    def effective_limit(self) -> int:
        return int(self.user.daily_watch_limit) + int(self.extra_quota_granted)

    @property
    def is_caught_up(self) -> bool:
        return self.watched_count >= self.effective_limit
