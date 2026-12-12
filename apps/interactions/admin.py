from django.contrib import admin
from .models import ClipLike, Comment, CommentLike, CommentReport, Collection, SavedClip


@admin.register(Comment)
class CommentAdmin(admin.ModelAdmin):
    list_display = (
        "author",
        "clip",
        "text",
        "is_pinned",
        "likes_count",
        "is_hidden_by_moderation",
        "created_at",
    )
    list_filter = ("is_pinned", "is_hidden_by_moderation")
    search_fields = ("text", "author__username")


@admin.register(CommentReport)
class CommentReportAdmin(admin.ModelAdmin):
    list_display = ("comment", "reporter", "reason", "resolved", "created_at")
    list_filter = ("resolved",)


@admin.register(Collection)
class CollectionAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "owner",
        "category",
        "reminder_enabled",
        "reminder_label",
        "clips_count",
    )
    list_filter = ("category", "reminder_enabled")


admin.site.register(ClipLike)
admin.site.register(CommentLike)
admin.site.register(SavedClip)
