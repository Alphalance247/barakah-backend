from django.contrib import admin
from .models import (
    Appeal,
    ClipReport,
    FingerprintDecision,
    MediaFingerprint,
    ModerationRun,
    ReviewTask,
    Strike,
)


@admin.register(ReviewTask)
class ReviewTaskAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "kind",
        "priority",
        "status",
        "clip",
        "proposed_code",
        "claimed_by",
        "decision",
        "created_at",
    )
    list_filter = ("kind", "status", "strike_recommended")
    search_fields = ("clip__title", "proposed_code", "reason_code")


@admin.register(ModerationRun)
class ModerationRunAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "clip",
        "attempt",
        "outcome",
        "decided_by",
        "reason_code",
        "ai_model",
        "escalated",
        "cost_usd",
        "latency_ms",
        "created_at",
    )
    list_filter = ("outcome", "decided_by", "escalated", "ai_model")


@admin.register(FingerprintDecision)
class FingerprintDecisionAdmin(admin.ModelAdmin):
    list_display = ("sha256", "decision", "reason_code", "source_clip", "decided_at")
    list_filter = ("decision",)
    search_fields = ("sha256", "reason_code")


@admin.register(ClipReport)
class ClipReportAdmin(admin.ModelAdmin):
    list_display = ("clip", "reporter", "category", "weight", "status", "created_at")
    list_filter = ("category", "status")


@admin.register(Strike)
class StrikeAdmin(admin.ModelAdmin):
    list_display = ("user", "reason_code", "clip", "revoked", "expires_at", "created_at")
    list_filter = ("revoked", "reason_code")


@admin.register(Appeal)
class AppealAdmin(admin.ModelAdmin):
    list_display = ("clip", "user", "status", "created_at")
    list_filter = ("status",)


@admin.register(MediaFingerprint)
class MediaFingerprintAdmin(admin.ModelAdmin):
    list_display = ("media", "kind", "value", "frame_ts_ms")
    list_filter = ("kind",)
