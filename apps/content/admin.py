"""
Django Admin Sacred Verification Queue for Barakah.
Allows scholars & moderators to bulk-approve or reject submitted clips with reasons.
"""
from django.contrib import admin
from django.utils import timezone
from .models import Topic, Clip, ClipMediaAsset


@admin.register(Topic)
class TopicAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "icon_name", "clips_count")
    prepopulated_fields = {"slug": ("name",)}


class ClipMediaAssetInline(admin.TabularInline):
    model = ClipMediaAsset
    extra = 0


@admin.register(Clip)
class ClipAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "scholar_name",
        "filter_key",
        "category_label",
        "is_popular_this_week",
        "format",
        "verification_status",
        "duration_seconds",
        "views_count",
        "saves_count",
        "created_at",
        "is_deleted_by_creator",
    )
    list_filter = (
        "verification_status",
        "is_popular_this_week",
        "filter_key",
        "format",
        "allow_tadabbur",
        "share_global_explore",
        "deleted_at",
    )

    def get_queryset(self, request):
        """
        Show creator-deleted clips here. The default manager hides them so no
        public surface can serve one, but moderation still needs to see a clip
        a user removed while it was under review.
        """
        return Clip.all_objects.get_queryset()

    @admin.display(boolean=True, description="Deleted by creator")
    def is_deleted_by_creator(self, obj) -> bool:
        return obj.deleted_at is not None
    list_editable = ("is_popular_this_week", "filter_key")
    search_fields = (
        "title",
        "scholar_name",
        "institute_name",
        "caption",
        "category_label",
        "quran_reference",
    )
    inlines = [ClipMediaAssetInline]
    fieldsets = (
        (
            "Media (Uploads directly to S3 & CloudFront)",
            {
                "fields": (
                    "video_file",
                    "poster_image",
                    "video_url",
                    "poster_url",
                    "lecture_source_url",
                    "duration_seconds",
                    "format",
                    "aspect_ratio",
                )
            },
        ),
        (
            "Clip Details & Attribution",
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
                    "topics",
                    "arabic_ayah",
                    "quran_reference",
                    "audio_track",
                    "location_name",
                )
            },
        ),
        (
            "Sacred Verification & Distribution",
            {
                "fields": (
                    "verification_status",
                    "verified_at",
                    "rejection_reason",
                    "is_popular_this_week",
                    "allow_tadabbur",
                    "share_global_explore",
                    "ai_audio_transcription",
                )
            },
        ),
        (
            "Engagement Counters",
            {
                "classes": ("collapse",),
                "fields": (
                    "views_count",
                    "likes_count",
                    "comments_count",
                    "saves_count",
                    "reshares_count",
                ),
            },
        ),
    )
    actions = ["approve_selected_clips"]

    @admin.action(description="Approve selected clips (Mark as Verified)")
    def approve_selected_clips(self, request, queryset):
        updated = queryset.update(
            verification_status=Clip.VerificationStatus.APPROVED,
            verified_at=timezone.now(),
            rejection_reason="",
        )
        self.message_user(
            request,
            f"Alhamdulillah, {updated} clip(s) approved and published to Barakah.",
        )
