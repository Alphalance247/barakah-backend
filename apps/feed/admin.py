"""
Django Admin registration for the Finite Daily Home Feed & Fajr Watch Quota (`apps.feed`).
Surfaces both 'Home Feed Reels (Explore & Following)' and 'Daily Fajr Watch Sessions'
inside the 'FINITE DAILY FEED & FAJR QUOTA' section in Django Admin.
"""
from django.contrib import admin
from django.utils import timezone
from .models import DailyWatchSession, HomeFeedReel


@admin.register(HomeFeedReel)
class HomeFeedReelAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "creator",
        "scholar_name",
        "video_url",
        "duration_seconds",
        "likes_count",
        "comments_count",
        "saves_count",
        "reshares_count",
        "verification_status",
        "share_global_explore",
        "created_at",
    )
    list_filter = (
        "verification_status",
        "share_global_explore",
        "filter_key",
        "is_popular_this_week",
    )
    list_editable = (
        "duration_seconds",
        "verification_status",
        "share_global_explore",
    )
    search_fields = (
        "title",
        "caption",
        "scholar_name",
        "institute_name",
        "video_url",
        "creator__email",
    )
    fieldsets = (
        (
            "Reel Video & Cover (Uploads directly to S3 & CloudFront)",
            {
                "fields": (
                    "video_file",
                    "poster_image",
                    "video_url",
                    "poster_url",
                    "duration_seconds",
                    "format",
                    "aspect_ratio",
                )
            },
        ),
        (
            "Content & Creator",
            {
                "fields": (
                    "creator",
                    "title",
                    "caption",
                    "scholar_name",
                    "institute_name",
                    "filter_key",
                    "category_label",
                    "topic_tags",
                    "arabic_ayah",
                    "quran_reference",
                )
            },
        ),
        (
            "Publishing & Verification",
            {
                "fields": (
                    "verification_status",
                    "verified_at",
                    "is_popular_this_week",
                    "allow_tadabbur",
                    "share_global_explore",
                )
            },
        ),
    )
    actions = ["publish_to_home_feed"]

    @admin.action(description="Approve & publish selected Reels to Home Feed")
    def publish_to_home_feed(self, request, queryset):
        updated = queryset.update(
            verification_status=HomeFeedReel.VerificationStatus.APPROVED,
            share_global_explore=True,
            verified_at=timezone.now(),
        )
        self.message_user(
            request,
            f"Published {updated} Reel(s) to the Home Feed.",
        )


@admin.register(DailyWatchSession)
class DailyWatchSessionAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "fajr_cycle_date",
        "watched_count",
        "extra_quota_granted",
        "effective_limit",
        "is_caught_up",
    )
    list_filter = ("fajr_cycle_date",)
    search_fields = ("user__email", "user__username")
