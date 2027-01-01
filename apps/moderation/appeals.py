"""When a final rejection can still be appealed. The rejected file is kept until then."""
from datetime import datetime, timedelta

from django.conf import settings

from apps.content.models import Clip, ClipUploadAttachment, UploadedMedia
from apps.moderation.models import Appeal

NON_APPEALABLE_CODES = ("DUPLICATE_REJECTED", "TECHNICAL")


def appeal_window() -> timedelta:
    return timedelta(days=settings.MODERATION_APPEAL_WINDOW_DAYS)


def appeal_deadline(clip: Clip) -> datetime:
    # Clips rejected before rejection_final_at existed fall back to their last change
    return (clip.rejection_final_at or clip.updated_at) + appeal_window()


def has_purged_media(clip: Clip) -> bool:
    return ClipUploadAttachment.objects.filter(
        clip=clip, media__status=UploadedMedia.Status.PURGED
    ).exists()


def appeal_block_reason(clip: Clip, now: datetime) -> tuple[str, str] | None:
    """Returns `(error_code, message)` when a finally-rejected clip cannot be appealed."""
    if (clip.rejection_code or "").upper() in NON_APPEALABLE_CODES:
        return "APPEAL_NOT_ELIGIBLE", "This rejection reason is not eligible for a second review."
    if Appeal.objects.filter(clip=clip).exists():
        return "ALREADY_APPEALED", "You have already requested a second review for this submission."
    if now > appeal_deadline(clip):
        return (
            "APPEAL_WINDOW_CLOSED",
            f"Second reviews must be requested within {settings.MODERATION_APPEAL_WINDOW_DAYS} days.",
        )
    if has_purged_media(clip):
        return (
            "APPEAL_FILE_UNAVAILABLE",
            "The file for this submission is no longer stored, so it cannot be reviewed again.",
        )
    return None
