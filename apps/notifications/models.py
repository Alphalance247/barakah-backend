"""
Push notification subscription models for Barakah PWA (Web Push + VAPID).
"""
from django.conf import settings
from django.db import models
from apps.common.models import TimeStampedUUIDModel


class PushSubscription(TimeStampedUUIDModel):
    """
    Stores a browser Web Push subscription for a user's device.
    A single user may have multiple active subscriptions (e.g. phone PWA + desktop browser).
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="push_subscriptions",
    )
    endpoint = models.TextField(unique=True)
    p256dh = models.CharField(max_length=255)
    auth = models.CharField(max_length=255)
    user_agent = models.CharField(max_length=255, blank=True, default="")
    is_active = models.BooleanField(default=True, db_index=True)
    failure_count = models.PositiveSmallIntegerField(default=0)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-updated_at"]
        indexes = [
            models.Index(fields=["user", "is_active"]),
        ]

    def __str__(self) -> str:
        return f"PushSubscription({self.user_id}, active={self.is_active})"
