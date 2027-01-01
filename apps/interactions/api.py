"""
API endpoints for Likes, Tadabbur Comments (/api/v1/interactions/), and Saved Collections (/api/v1/saved/).
Zero dummy thumbnails or pre-fabricated items: returns strictly what the authenticated user has saved or created.
"""
import uuid
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F, Max, Prefetch, Q
from django.http import HttpRequest
from django.utils import timezone
from ninja import Router
from apps.accounts.api import StructuredAPIError
from apps.accounts.auth import get_optional_user, require_authenticated_user
from apps.accounts.models import CreatorFollow, User
from apps.common.cdn import (
    resolve_cdn_hls_url,
    resolve_cdn_poster_url,
    resolve_cdn_thumbnail_url,
    resolve_cdn_video_url,
    resolve_clip_media_payload,
)
from apps.common.ratelimit import rate_limit
from apps.common.realtime import get_events_since, publish_realtime_event
from apps.common.validators import clean_avatar_url, contains_profanity, parse_uuid_or_none
from apps.content.models import Clip
from apps.feed.api import slugify_scholar_name
from apps.feed.schemas import FeedClipSchema
from apps.moderation.models import ClipReport, ReviewTask
from apps.moderation.schemas import ClipReportInput
from apps.moderation.services import hide as hide_clip, send_to_review
from apps.moderation.trust import compute_report_weight
from apps.notifications.services import notify_comment_activity
from .models import (
    ClipLike,
    ClipReshare,
    Comment,
    CommentLike,
    CommentReport,
    Collection,
    SavedClip,
)
from .schemas import (
    CreateCommentInput,
    CommentReplyOutput,
    CommentOutput,
    ClipCommentsResponseSchema,
    CreateCollectionInput,
    SavedCollectionItemSchema,
    SavedReelItemSchema,
    NextReflectionReminderSchema,
    SavedOverviewResponseSchema,
    SavedWatchResponseSchema,
)

interactions_router = Router()
saved_router = Router()


def _require_uuid(raw_id: str, code: str, message: str) -> uuid.UUID:
    parsed = parse_uuid_or_none(raw_id)
    if parsed is None:
        raise StructuredAPIError(status_code=404, code=code, message=message)
    return parsed


def sync_clip_saves_count(clip_id) -> int:
    """Recomputes exact distinct-user saves_count so collection add/remove never drifts."""
    total = (
        SavedClip.objects.filter(clip_id=clip_id)
        .values("user_id")
        .distinct()
        .count()
    )
    Clip.objects.filter(id=clip_id).update(saves_count=total)
    return total


def _format_compact_views(views: int) -> str:
    if views >= 1_000_000:
        return f"{views / 1_000_000:.1f}M"
    if views >= 1_000:
        val = views / 1_000
        return f"{int(val)}k" if val >= 100 else f"{val:.1f}k".replace(".0k", "k")
    return str(views)


def _format_duration_mmss(seconds: int) -> str:
    mins = max(0, seconds) // 60
    secs = max(0, seconds) % 60
    return f"{mins:02d}:{secs:02d}"


def _serialize_collection(
    col: Collection,
    request: HttpRequest | None = None,
) -> SavedCollectionItemSchema:
    """
    Serializes a user's private Collection using SQL counts and ONLY the top 4 clip thumbnails
    (never scans thousands of items or forces <video> covers on the client).
    """
    # Joins to Clip from SavedClip, so the deleted filter must be explicit.
    col_qs = SavedClip.objects.filter(
        user=col.owner, collection=col, clip__deleted_at__isnull=True
    )
    real_count = col_qs.values("clip_id").distinct().count()
    preview_items = list(
        col_qs.select_related("clip").order_by("-created_at")[:12]
    )
    seen_cids: set[str] = set()
    real_thumbs: list[str] = []
    real_videos: list[str] = []
    for item in preview_items:
        cid = str(item.clip_id)
        if cid in seen_cids:
            continue
        seen_cids.add(cid)
        thumb = resolve_cdn_thumbnail_url(
            item.clip.resolved_thumbnail_url, item.clip.resolved_poster_url
        )
        vid = resolve_cdn_video_url(item.clip.resolved_video_url, request=request)
        if thumb:
            real_thumbs.append(thumb)
        if vid:
            real_videos.append(vid)
        if len(real_thumbs) >= 4 and len(real_videos) >= 4:
            break

    if col.clips_count != real_count:
        Collection.objects.filter(id=col.id).update(clips_count=real_count)

    return SavedCollectionItemSchema(
        id=str(col.id),
        filter_category=col.category,
        title=col.title,
        clips_count=real_count,
        is_private=col.is_private,
        reminder_enabled=col.reminder_enabled,
        reminder_label=col.reminder_label,
        top_badge_icon=col.top_badge_icon
        or ("notifications" if col.reminder_enabled else "folder"),
        top_badge_filled=col.top_badge_filled,
        bottom_text=col.reminder_label
        if col.reminder_label
        else (f"{real_count} saved" if real_count > 0 else "Empty folder"),
        bottom_icon="alarm" if col.reminder_enabled else "",
        bottom_color_class=col.bottom_color_class or "text-on-surface-variant",
        thumbnails=real_thumbs[:4],
        video_urls=real_videos[:4],
    )


def _serialize_saved_clip(
    saved_item: SavedClip,
    collection_ids_for_clip: list[str],
    request: HttpRequest | None = None,
) -> SavedReelItemSchema:
    clip = saved_item.clip
    uploader_name = (
        (clip.creator.full_name or clip.creator.username)
        if clip.creator
        else clip.scholar_name
    )
    filter_cat = "duas" if (clip.filter_key or "").lower() == "duas" else "series"
    return SavedReelItemSchema(
        id=str(clip.id),
        saved_id=str(saved_item.id),
        collection_id=str(saved_item.collection_id) if saved_item.collection_id else None,
        collection_ids=collection_ids_for_clip,
        filter_category=filter_cat,
        title=clip.title or clip.caption[:55],
        scholar_name=uploader_name,
        top_right_icon="play_circle",
        meta_icon="schedule",
        meta_label=_format_duration_mmss(clip.duration_seconds),
        image_url=resolve_cdn_thumbnail_url(
            clip.resolved_thumbnail_url, clip.resolved_poster_url
        ),
        video_url=resolve_cdn_video_url(clip.resolved_video_url, request=request),
        alt=f"{clip.title} uploaded by {uploader_name}",
        duration_seconds=clip.duration_seconds,
    )


@interactions_router.get("/realtime")
@rate_limit("realtime_poll", limit=240, window_seconds=60)
def poll_realtime_events(
    request,
    since_seq: int = 0,
    clip_id: str | None = None,
):
    latest_seq, events = get_events_since(since_seq, clip_id=clip_id)
    return {
        "status": "ok",
        "latest_seq": latest_seq,
        "events": events,
    }


@interactions_router.post("/clips/{clip_id}/like")
@rate_limit("clip_like", limit=60, window_seconds=60)
def toggle_clip_like(request, clip_id: str):
    """Protected Endpoint: Toggles a heart like on an APPROVED clip atomically (safe against double-taps)."""
    user = require_authenticated_user(request)
    clip_uuid = _require_uuid(clip_id, "CLIP_NOT_FOUND", "Clip not found.")
    clip = Clip.objects.filter(
        id=clip_uuid,
        verification_status=Clip.VerificationStatus.APPROVED,
    ).first()
    if not clip:
        raise StructuredAPIError(
            status_code=404,
            code="CLIP_NOT_FOUND",
            message="Clip not found.",
        )

    with transaction.atomic():
        existing = ClipLike.objects.select_for_update().filter(user=user, clip=clip).first()
        if existing:
            existing.delete()
            is_liked = False
        else:
            try:
                with transaction.atomic():
                    ClipLike.objects.create(user=user, clip=clip)
            except IntegrityError:
                pass
            is_liked = True

        live_likes = ClipLike.objects.filter(clip=clip).count()
        Clip.objects.filter(id=clip.id).update(likes_count=live_likes)

    # Never broadcast the liker's username to other users — only the aggregate count
    publish_realtime_event(
        event_type="clip_liked",
        clip_id=str(clip.id),
        payload={
            "clip_id": str(clip.id),
            "likes_count": live_likes,
        },
    )
    return {
        "status": "ok",
        "clip_id": str(clip.id),
        "is_liked": is_liked,
        "likes_count": live_likes,
    }


@interactions_router.post("/clips/{clip_id}/reshare")
@rate_limit("clip_reshare", limit=40, window_seconds=60)
def reshare_clip(request, clip_id: str):
    """Protected Endpoint: Toggles a user's reshare on an APPROVED clip atomically (safe against double-taps)."""
    user = require_authenticated_user(request)
    clip_uuid = _require_uuid(clip_id, "CLIP_NOT_FOUND", "Clip not found.")
    clip = Clip.objects.filter(
        id=clip_uuid,
        verification_status=Clip.VerificationStatus.APPROVED,
    ).first()
    if not clip:
        raise StructuredAPIError(
            status_code=404,
            code="CLIP_NOT_FOUND",
            message="Clip not found.",
        )

    with transaction.atomic():
        existing = ClipReshare.objects.select_for_update().filter(user=user, clip=clip).first()
        if existing:
            existing.delete()
            is_reshared = False
        else:
            try:
                with transaction.atomic():
                    ClipReshare.objects.create(user=user, clip=clip)
            except IntegrityError:
                pass
            is_reshared = True

        live_reshares = ClipReshare.objects.filter(clip=clip).count()
        Clip.objects.filter(id=clip.id).update(reshares_count=live_reshares)

    publish_realtime_event(
        event_type="clip_reshared",
        clip_id=str(clip.id),
        payload={
            "clip_id": str(clip.id),
            "reshares_count": live_reshares,
        },
    )
    return {
        "status": "ok",
        "clip_id": str(clip.id),
        "is_reshared": is_reshared,
        "reshares_count": live_reshares,
    }


@interactions_router.post("/clips/{clip_id}/report")
@rate_limit("clip_report", limit=15, window_seconds=60)
def report_clip(request: HttpRequest, clip_id: str, payload: ClipReportInput):
    """
    Protected Endpoint (§6.7): Submits a community report on an APPROVED clip (one per user per clip).
    Automatically hides the clip (`HIDDEN_PENDING_REVIEW`) and opens a high-priority review task
    once weighted reports reach >= 3.0, or immediately on an EXTREMISM report from a TRUSTED user.
    """
    from decimal import Decimal
    from django.db.models import Sum

    user = require_authenticated_user(request)
    clip_uuid = _require_uuid(clip_id, "CLIP_NOT_FOUND", "Clip not found.")
    clip = Clip.objects.filter(
        id=clip_uuid,
        verification_status=Clip.VerificationStatus.APPROVED,
    ).first()
    if not clip:
        raise StructuredAPIError(
            status_code=404,
            code="CLIP_NOT_FOUND",
            message="Clip not found.",
        )

    weight = compute_report_weight(user)
    with transaction.atomic():
        report_obj, created = ClipReport.objects.get_or_create(
            clip=clip,
            reporter=user,
            defaults={
                "category": payload.category,
                "note": payload.note.strip()[:300],
                "weight": weight,
                "status": ClipReport.Status.OPEN,
            },
        )
        if not created:
            return {
                "status": "already_reported",
                "clip_id": str(clip.id),
                "message": "You have already reported this clip. Our team will review it.",
            }

        total_weight = (
            ClipReport.objects.filter(clip=clip, status=ClipReport.Status.OPEN)
            .aggregate(total=Sum("weight"))
            .get("total")
            or Decimal("0.00")
        )
        is_trusted_extremism = payload.category == ClipReport.Category.EXTREMISM and (
            user.trust_level == User.TrustLevel.TRUSTED or user.is_staff
        )
        if is_trusted_extremism or total_weight >= Decimal("3.00"):
            hide_clip(clip, by="reports")
            send_to_review(
                clip,
                kind=ReviewTask.Kind.REPORTED,
                priority=100 if is_trusted_extremism else 80,
                reviewer_note=f"Auto-hidden by community reports (weight={total_weight}, latest={payload.category}).",
            )
        else:
            send_to_review(
                clip,
                kind=ReviewTask.Kind.REPORTED,
                priority=80,
                reviewer_note=f"Reported ({payload.category}, weight={total_weight}).",
            )

    return {
        "status": "reported",
        "clip_id": str(clip.id),
        "message": "JazakAllahu khayran. Your report has been received and our team will review it.",
    }


def _format_relative_time_ago(dt) -> str:
    if not dt:
        return "Just now"
    delta_secs = max(0, int((timezone.now() - dt).total_seconds()))
    if delta_secs < 45:
        return "Just now"
    if delta_secs < 3600:
        return f"{delta_secs // 60}m ago"
    if delta_secs < 86400:
        return f"{delta_secs // 3600}h ago"
    if delta_secs < 86400 * 30:
        return f"{delta_secs // 86400}d ago"
    return dt.strftime("%b %d")


def _recompute_clip_comments_count(clip_id) -> int:
    total = Comment.objects.filter(
        clip_id=clip_id,
        is_hidden_by_moderation=False,
    ).count()
    Clip.objects.filter(id=clip_id).update(comments_count=total)
    return total


def _serialize_reply(
    reply_obj: Comment,
    clip_creator_id,
    liked_ids: set[str],
    current_user,
) -> CommentReplyOutput:
    rid = str(reply_obj.id)
    can_del = bool(
        current_user
        and (
            current_user.id == reply_obj.author_id
            or current_user.id == clip_creator_id
            or current_user.is_staff
        )
    )
    return CommentReplyOutput(
        id=rid,
        parent_id=str(reply_obj.parent_id),
        author=reply_obj.author.full_name or reply_obj.author.username,
        author_username=reply_obj.author.username,
        avatar=clean_avatar_url(reply_obj.author.avatar_url),
        time_ago=_format_relative_time_ago(reply_obj.created_at),
        created_at_iso=reply_obj.created_at.isoformat(),
        text=reply_obj.text,
        likes=reply_obj.likes_count,
        is_liked=rid in liked_ids,
        is_verified=reply_obj.author.is_verified_creator,
        is_creator_author=reply_obj.author_id == clip_creator_id,
        can_delete=can_del,
    )


def _serialize_comment(
    comment_obj: Comment,
    clip_creator_id,
    liked_ids: set[str],
    current_user,
    replies_list: list[Comment] | None = None,
) -> CommentOutput:
    cid = str(comment_obj.id)
    is_clip_owner = bool(current_user and current_user.id == clip_creator_id)
    can_del = bool(
        current_user
        and (
            current_user.id == comment_obj.author_id
            or is_clip_owner
            or current_user.is_staff
        )
    )
    serialized_replies = [
        _serialize_reply(r, clip_creator_id, liked_ids, current_user)
        for r in (replies_list or [])
    ]
    return CommentOutput(
        id=cid,
        parent_id=str(comment_obj.parent_id) if comment_obj.parent_id else None,
        author=comment_obj.author.full_name or comment_obj.author.username,
        author_username=comment_obj.author.username,
        avatar=clean_avatar_url(comment_obj.author.avatar_url),
        time_ago=_format_relative_time_ago(comment_obj.created_at),
        created_at_iso=comment_obj.created_at.isoformat(),
        text=comment_obj.text,
        likes=comment_obj.likes_count,
        is_liked=cid in liked_ids,
        is_pinned=comment_obj.is_pinned,
        is_verified=comment_obj.author.is_verified_creator,
        is_creator_author=comment_obj.author_id == clip_creator_id,
        can_delete=can_del,
        can_pin=(is_clip_owner or bool(current_user and current_user.is_staff))
        and comment_obj.parent_id is None,
        reply_count=len(serialized_replies),
        replies=serialized_replies,
    )


@interactions_router.get(
    "/clips/{clip_id}/comments",
    response=ClipCommentsResponseSchema,
)
@rate_limit("comments_read", limit=120, window_seconds=60)
def list_clip_comments(request: HttpRequest, clip_id: str):
    """
    Public/Optional-Auth Endpoint: Returns real database top-level comments + threaded replies,
    user like states, pin/delete permissions, and exact `total_comments_count` (zero dummy data).
    """
    clip_uuid = _require_uuid(clip_id, "CLIP_NOT_FOUND", "Clip not found.")
    clip = Clip.objects.filter(
        id=clip_uuid,
        verification_status=Clip.VerificationStatus.APPROVED,
    ).first()
    if not clip:
        raise StructuredAPIError(
            status_code=404,
            code="CLIP_NOT_FOUND",
            message="Clip not found.",
        )

    current_user = get_optional_user(request)
    liked_ids: set[str] = set()
    if current_user:
        liked_ids = {
            str(cid)
            for cid in CommentLike.objects.filter(
                user=current_user,
                comment__clip_id=clip.id,
            ).values_list("comment_id", flat=True)
        }

    visible_replies_qs = (
        Comment.objects.filter(is_hidden_by_moderation=False)
        .select_related("author")
        .order_by("created_at")
    )
    top_comments = list(
        Comment.objects.filter(
            clip=clip,
            parent__isnull=True,
            is_hidden_by_moderation=False,
        )
        .select_related("author")
        .prefetch_related(Prefetch("replies", queryset=visible_replies_qs, to_attr="visible_replies"))
        .order_by("-is_pinned", "-created_at")[:80]
    )

    serialized = [
        _serialize_comment(
            c,
            clip_creator_id=clip.creator_id,
            liked_ids=liked_ids,
            current_user=current_user,
            replies_list=getattr(c, "visible_replies", []),
        )
        for c in top_comments
    ]

    total_count = _recompute_clip_comments_count(clip.id)
    return ClipCommentsResponseSchema(
        clip_id=str(clip.id),
        allow_tadabbur=clip.allow_tadabbur,
        total_comments_count=total_count,
        is_clip_owner=bool(current_user and current_user.id == clip.creator_id),
        comments=serialized,
    )


@interactions_router.post("/clips/{clip_id}/comments", response=CommentOutput)
@rate_limit("comment_create", limit=25, window_seconds=60)
def create_clip_comment(request: HttpRequest, clip_id: str, payload: CreateCommentInput):
    """
    Protected Endpoint: Validates respectful discourse, stores top-level comment or threaded reply
    in the database, updates exact `Clip.comments_count`, and broadcasts `comment_created` via WebSocket.
    """
    user = require_authenticated_user(request)
    clean_text = payload.text.strip()
    if not clean_text:
        raise StructuredAPIError(
            status_code=400,
            code="EMPTY_COMMENT",
            message="Please enter a reflection before sending.",
        )
    if contains_profanity(clean_text):
        raise StructuredAPIError(
            status_code=400,
            code="PROFANITY_DETECTED",
            message="Please keep discourse respectful and beneficial.",
            field_errors={"text": "Comment contains disallowed language."},
        )

    clip_uuid = _require_uuid(clip_id, "CLIP_NOT_FOUND", "Clip not found.")
    clip = Clip.objects.filter(
        id=clip_uuid,
        verification_status=Clip.VerificationStatus.APPROVED,
    ).first()
    if not clip:
        raise StructuredAPIError(
            status_code=404,
            code="CLIP_NOT_FOUND",
            message="Clip not found.",
        )
    if not clip.allow_tadabbur:
        raise StructuredAPIError(
            status_code=403,
            code="COMMENTS_DISABLED",
            message="Tadabbur comments are turned off for this upload.",
        )

    parent_obj: Comment | None = None
    if payload.parent_id:
        parent_uuid = _require_uuid(
            payload.parent_id,
            "PARENT_COMMENT_NOT_FOUND",
            "The comment you are replying to no longer exists.",
        )
        candidate_parent = Comment.objects.filter(
            id=parent_uuid,
            clip=clip,
            is_hidden_by_moderation=False,
        ).first()
        if not candidate_parent:
            raise StructuredAPIError(
                status_code=404,
                code="PARENT_COMMENT_NOT_FOUND",
                message="The comment you are replying to no longer exists.",
            )
        # Keep threads clean 1-level deep
        parent_obj = candidate_parent.parent if candidate_parent.parent_id else candidate_parent

    comment_obj = Comment.objects.create(
        clip=clip,
        author=user,
        parent=parent_obj,
        text=clean_text,
        likes_count=0,
    )

    total_count = _recompute_clip_comments_count(clip.id)
    output = _serialize_comment(
        comment_obj,
        clip_creator_id=clip.creator_id,
        liked_ids=set(),
        current_user=user,
        replies_list=[],
    )

    # Broadcast a neutral public copy (without caller-specific `can_delete`/`can_pin` flags) to WebSocket subscribers
    public_broadcast_comment = _serialize_comment(
        comment_obj,
        clip_creator_id=clip.creator_id,
        liked_ids=set(),
        current_user=None,
        replies_list=[],
    ).dict()

    publish_realtime_event(
        event_type="comment_created",
        clip_id=str(clip.id),
        payload={
            "clip_id": str(clip.id),
            "comments_count": total_count,
            "parent_id": str(parent_obj.id) if parent_obj else None,
            "comment": public_broadcast_comment,
        },
    )
    try:
        notify_comment_activity(comment_obj)
    except Exception:
        pass
    return output


@interactions_router.post("/comments/{comment_id}/like")
@rate_limit("comment_like", limit=60, window_seconds=60)
def toggle_comment_like(request: HttpRequest, comment_id: str):
    """Protected Endpoint: Toggles liking a comment or reply atomically and broadcasts `comment_liked` via WebSocket."""
    user = require_authenticated_user(request)
    comment_uuid = _require_uuid(comment_id, "COMMENT_NOT_FOUND", "Comment not found.")
    comment_obj = Comment.objects.filter(
        id=comment_uuid,
        is_hidden_by_moderation=False,
    ).first()
    if not comment_obj:
        raise StructuredAPIError(
            status_code=404,
            code="COMMENT_NOT_FOUND",
            message="Comment not found.",
        )

    with transaction.atomic():
        existing = CommentLike.objects.select_for_update().filter(
            user=user, comment=comment_obj
        ).first()
        if existing:
            existing.delete()
            is_liked = False
        else:
            try:
                with transaction.atomic():
                    CommentLike.objects.create(user=user, comment=comment_obj)
            except IntegrityError:
                pass
            is_liked = True

        live_likes = CommentLike.objects.filter(comment=comment_obj).count()
        Comment.objects.filter(id=comment_obj.id).update(likes_count=live_likes)

    publish_realtime_event(
        event_type="comment_liked",
        clip_id=str(comment_obj.clip_id),
        payload={
            "clip_id": str(comment_obj.clip_id),
            "comment_id": str(comment_obj.id),
            "parent_id": str(comment_obj.parent_id) if comment_obj.parent_id else None,
            "likes_count": live_likes,
        },
    )
    return {
        "status": "ok",
        "comment_id": str(comment_obj.id),
        "is_liked": is_liked,
        "likes_count": live_likes,
    }


@interactions_router.post("/comments/{comment_id}/pin")
@rate_limit("comment_pin", limit=20, window_seconds=60)
def toggle_comment_pin(request: HttpRequest, comment_id: str):
    """Protected Endpoint: Allows the clip uploader (or staff) to pin/unpin a top-level comment and broadcasts `comment_pinned`."""
    user = require_authenticated_user(request)
    comment_uuid = _require_uuid(comment_id, "COMMENT_NOT_FOUND", "Comment not found.")
    comment_obj = (
        Comment.objects.select_related("clip")
        .filter(id=comment_uuid, is_hidden_by_moderation=False)
        .first()
    )
    if not comment_obj:
        raise StructuredAPIError(
            status_code=404,
            code="COMMENT_NOT_FOUND",
            message="Comment not found.",
        )
    if comment_obj.parent_id is not None:
        raise StructuredAPIError(
            status_code=400,
            code="CANNOT_PIN_REPLY",
            message="Only top-level comments can be pinned.",
        )
    if comment_obj.clip.creator_id != user.id and not user.is_staff:
        raise StructuredAPIError(
            status_code=403,
            code="FORBIDDEN",
            message="Only the uploader of this clip can pin a comment.",
        )

    next_pinned = not comment_obj.is_pinned
    if next_pinned:
        Comment.objects.filter(
            clip_id=comment_obj.clip_id,
            is_pinned=True,
        ).exclude(id=comment_obj.id).update(is_pinned=False)
    comment_obj.is_pinned = next_pinned
    comment_obj.save(update_fields=["is_pinned", "updated_at"])

    publish_realtime_event(
        event_type="comment_pinned",
        clip_id=str(comment_obj.clip_id),
        payload={
            "clip_id": str(comment_obj.clip_id),
            "comment_id": str(comment_obj.id),
            "is_pinned": next_pinned,
        },
    )
    return {
        "status": "ok",
        "comment_id": str(comment_obj.id),
        "is_pinned": next_pinned,
    }


@interactions_router.delete("/comments/{comment_id}")
@rate_limit("comment_delete", limit=30, window_seconds=60)
def delete_clip_comment(request: HttpRequest, comment_id: str):
    """Protected Endpoint: Deletes a user's own comment (or any comment on their own clip) and broadcasts `comment_deleted`."""
    user = require_authenticated_user(request)
    comment_uuid = _require_uuid(
        comment_id, "COMMENT_NOT_FOUND", "Comment already deleted or not found."
    )
    comment_obj = Comment.objects.select_related("clip").filter(id=comment_uuid).first()
    if not comment_obj:
        raise StructuredAPIError(
            status_code=404,
            code="COMMENT_NOT_FOUND",
            message="Comment already deleted or not found.",
        )
    if (
        comment_obj.author_id != user.id
        and comment_obj.clip.creator_id != user.id
        and not user.is_staff
    ):
        raise StructuredAPIError(
            status_code=403,
            code="FORBIDDEN",
            message="You can only delete your own comments.",
        )

    clip_id = comment_obj.clip_id
    parent_id_str = str(comment_obj.parent_id) if comment_obj.parent_id else None
    deleted_id = str(comment_obj.id)
    comment_obj.delete()

    total_count = _recompute_clip_comments_count(clip_id)
    publish_realtime_event(
        event_type="comment_deleted",
        clip_id=str(clip_id),
        payload={
            "clip_id": str(clip_id),
            "comment_id": deleted_id,
            "parent_id": parent_id_str,
            "comments_count": total_count,
        },
    )
    return {
        "status": "deleted",
        "comment_id": deleted_id,
        "comments_count": total_count,
    }


@interactions_router.post("/comments/{comment_id}/report")
@rate_limit("comment_report", limit=15, window_seconds=60)
def report_comment(request: HttpRequest, comment_id: str):
    """Protected Endpoint: Persists a `CommentReport` row for sanctuary moderation review."""
    user = require_authenticated_user(request)
    comment_uuid = _require_uuid(comment_id, "COMMENT_NOT_FOUND", "Comment not found.")
    comment_obj = Comment.objects.filter(id=comment_uuid).first()
    if not comment_obj:
        raise StructuredAPIError(
            status_code=404,
            code="COMMENT_NOT_FOUND",
            message="Comment not found.",
        )
    CommentReport.objects.get_or_create(
        comment=comment_obj,
        reporter=user,
        defaults={"reason": "Reported from Comments Sheet"},
    )
    return {
        "status": "reported",
        "comment_id": str(comment_obj.id),
        "reported_by": user.username,
        "message": "Report received. Our moderation team will review.",
    }


SAVED_REELS_PAGE_SIZE = 6


@saved_router.get("", response=SavedOverviewResponseSchema)
@saved_router.get("/", response=SavedOverviewResponseSchema)
@rate_limit("saved_read", limit=60, window_seconds=60)
def list_saved_and_collections(
    request: HttpRequest,
    filter_category: str = "all",
    collection_id: str = "",
    q: str = "",
    limit: int = SAVED_REELS_PAGE_SIZE,
    offset: int = 0,
):
    """
    Protected Endpoint: Returns the authenticated user's Collections (on offset == 0)
    and SQL-paginated bookmarked Clips (`SavedClip`, default 6-by-6) without ever loading
    the user's full saved history into Python memory.
    """
    user = require_authenticated_user(request)
    safe_limit = max(1, min(int(limit), 60))
    safe_offset = max(0, int(offset))
    clean_filter = filter_category.strip().lower() or "all"
    clean_col_id = collection_id.strip()
    clean_q = q.strip()

    all_user_collections = Collection.objects.filter(owner=user)
    if safe_offset == 0:
        total_collections_count = all_user_collections.count()
        total_saved_reels_count = (
            SavedClip.objects.filter(user=user, clip__deleted_at__isnull=True)
            .values("clip_id")
            .distinct()
            .count()
        )
        active_reminders_count = all_user_collections.filter(reminder_enabled=True).count()
        total_items = total_saved_reels_count

        collections_qs = all_user_collections
        if clean_q:
            collections_qs = collections_qs.filter(
                Q(title__icontains=clean_q)
                | Q(bottom_text__icontains=clean_q)
                | Q(reminder_label__icontains=clean_q)
            )
        if clean_filter not in ("all", "collections"):
            collections_qs = collections_qs.filter(category__iexact=clean_filter)

        serialized_collections = [
            _serialize_collection(col, request=request) for col in collections_qs[:30]
        ]
        first_reminder_col = all_user_collections.filter(reminder_enabled=True).first()
    else:
        total_collections_count = 0
        total_saved_reels_count = 0
        active_reminders_count = 0
        total_items = 0
        serialized_collections = []
        first_reminder_col = None

    # Filter saved reels & paginate DISTINCT clip_ids strictly in SQL (scales cleanly to 100k+ saves)
    # `clip__deleted_at__isnull=True` is explicit because this query starts at
    # SavedClip and joins to Clip, so Clip's default manager does not apply:
    # without it, a post its creator deleted would still sit in people's saves.
    saved_clips_qs = SavedClip.objects.filter(user=user, clip__deleted_at__isnull=True)
    if clean_col_id:
        col_uuid = parse_uuid_or_none(clean_col_id)
        if col_uuid is None:
            saved_clips_qs = saved_clips_qs.none()
        else:
            saved_clips_qs = saved_clips_qs.filter(collection_id=col_uuid)
    if clean_q:
        saved_clips_qs = saved_clips_qs.filter(
            Q(clip__title__icontains=clean_q)
            | Q(clip__caption__icontains=clean_q)
            | Q(clip__scholar_name__icontains=clean_q)
            | Q(clip__category_label__icontains=clean_q)
        )
    if clean_filter == "duas":
        saved_clips_qs = saved_clips_qs.filter(clip__filter_key__iexact="duas")
    elif clean_filter == "series":
        saved_clips_qs = saved_clips_qs.exclude(clip__filter_key__iexact="duas")

    page_clip_rows = list(
        saved_clips_qs.values("clip_id")
        .annotate(latest_saved=Max("created_at"))
        .order_by("-latest_saved")[safe_offset : safe_offset + safe_limit + 1]
    )
    has_more = len(page_clip_rows) > safe_limit
    page_clip_ids = [row["clip_id"] for row in page_clip_rows[:safe_limit]]

    # Hydrate ONLY the <=6 SavedClip rows for this page + their collection memberships
    serialized_reels: list[SavedReelItemSchema] = []
    if page_clip_ids:
        clip_collections_map: dict[str, list[str]] = {}
        for cid_val, col_id_val in (
            SavedClip.objects.filter(
                user=user, clip_id__in=page_clip_ids, collection_id__isnull=False
            ).values_list("clip_id", "collection_id")
        ):
            c_str = str(cid_val)
            col_str = str(col_id_val)
            clip_collections_map.setdefault(c_str, [])
            if col_str not in clip_collections_map[c_str]:
                clip_collections_map[c_str].append(col_str)

        hydrated_rows = list(
            saved_clips_qs.filter(clip_id__in=page_clip_ids)
            .select_related("clip", "clip__creator")
            .order_by("-created_at")
        )
        by_clip_id: dict[str, SavedClip] = {}
        for sc in hydrated_rows:
            cid_s = str(sc.clip_id)
            if cid_s not in by_clip_id:
                by_clip_id[cid_s] = sc

        for cid_val in page_clip_ids:
            sc_obj = by_clip_id.get(str(cid_val))
            if sc_obj:
                serialized_reels.append(
                    _serialize_saved_clip(
                        sc_obj,
                        collection_ids_for_clip=clip_collections_map.get(str(cid_val), []),
                        request=request,
                    )
                )

    next_offset = safe_offset + len(serialized_reels)

    # Determine truthful reminder banner from user's active reminder collection if any
    reminder_title = (
        f"🌅 {first_reminder_col.title} • {first_reminder_col.reminder_label}"
        if first_reminder_col and first_reminder_col.reminder_label
        else "🌅 Fajr Reflection • 05:45 AM"
    )

    return SavedOverviewResponseSchema(
        user=user.username,
        filter_category=clean_filter,
        query=clean_q,
        total_items=total_items,
        total_collections_count=total_collections_count,
        total_saved_reels_count=total_saved_reels_count,
        active_reminders_count=active_reminders_count,
        next_reflection_reminder=NextReflectionReminderSchema(
            title=reminder_title,
            subtitle="Create a Daily Reminder collection to schedule reflection prompts."
            if active_reminders_count == 0
            else "Gentle prompts to revisit your saved reminders at your chosen times.",
            active=active_reminders_count > 0,
        ),
        collections=serialized_collections,
        saved_reels=serialized_reels,
        has_more=has_more,
        next_offset=next_offset if has_more else None,
    )


SAVED_WATCH_PAGE_SIZE = 100
SAVED_WATCH_FOCUS_LEAD_IN = 2


@saved_router.get("/watch", response=SavedWatchResponseSchema)
@rate_limit("saved_watch", limit=90, window_seconds=60)
def get_saved_watch_queue(
    request: HttpRequest,
    focus_clip_id: str = "",
    collection_id: str = "",
    filter_category: str = "all",
    q: str = "",
    cursor: int = 0,
    limit: int = SAVED_WATCH_PAGE_SIZE,
):
    """
    Protected Endpoint: Returns the user's bookmarked clips as full playable `FeedClipSchema` objects
    for `/saved/watch`. 100% exempt from `DailyWatchSession` quota so users can always watch, revisit,
    and interact with their saved clips or collections even after reaching their daily feed limit.
    """
    user = require_authenticated_user(request)
    clean_focus = focus_clip_id.strip()
    clean_col_id = collection_id.strip()
    clean_filter = filter_category.strip().lower() or "all"
    clean_q = q.strip()
    max_cap = getattr(settings, "BARAKAH_MAX_CLIP_DURATION_SECONDS", 180)

    collection_title = ""
    col_uuid = parse_uuid_or_none(clean_col_id) if clean_col_id else None
    if col_uuid:
        col_obj = Collection.objects.filter(id=col_uuid, owner=user).first()
        if col_obj:
            collection_title = col_obj.title

    saved_qs = (
        SavedClip.objects.filter(user=user)
        .select_related("clip", "clip__creator")
        .order_by("-created_at")
    )
    if clean_col_id:
        if col_uuid is None:
            saved_qs = saved_qs.none()
        else:
            saved_qs = saved_qs.filter(collection_id=col_uuid)
    if clean_q:
        saved_qs = saved_qs.filter(
            Q(clip__title__icontains=clean_q)
            | Q(clip__caption__icontains=clean_q)
            | Q(clip__scholar_name__icontains=clean_q)
            | Q(clip__category_label__icontains=clean_q)
        )
    if clean_filter == "duas":
        saved_qs = saved_qs.filter(clip__filter_key__iexact="duas")
    elif clean_filter == "series":
        saved_qs = saved_qs.exclude(clip__filter_key__iexact="duas")

    # Order and dedupe on ids alone, then hydrate only the requested window
    ordered_ids = list(
        dict.fromkeys(
            saved_qs.filter(
                clip__verification_status=Clip.VerificationStatus.APPROVED,
                clip__deleted_at__isnull=True,
            ).values_list("clip_id", flat=True)
        )
    )
    total_count = len(ordered_ids)
    safe_limit = max(1, min(int(limit), SAVED_WATCH_PAGE_SIZE))
    focus_uuid = parse_uuid_or_none(clean_focus) if clean_focus else None
    if cursor:
        start_idx = max(0, min(int(cursor), total_count))
    elif focus_uuid and focus_uuid in ordered_ids:
        start_idx = max(0, ordered_ids.index(focus_uuid) - SAVED_WATCH_FOCUS_LEAD_IN)
    else:
        start_idx = 0
    end_idx = min(start_idx + safe_limit, total_count)
    window_ids = ordered_ids[start_idx:end_idx]
    clip_by_id = {
        c.id: c
        for c in Clip.objects.filter(id__in=window_ids)
        .select_related("creator")
        .prefetch_related("media_assets")
    }

    liked_clip_ids = {
        str(cid)
        for cid in ClipLike.objects.filter(user=user, clip_id__in=window_ids).values_list(
            "clip_id", flat=True
        )
    }
    reshared_clip_ids = {
        str(cid)
        for cid in ClipReshare.objects.filter(user=user, clip_id__in=window_ids).values_list(
            "clip_id", flat=True
        )
    }
    followed_creator_ids = set(
        CreatorFollow.objects.filter(
            follower=user, creator_id__in=[c.creator_id for c in clip_by_id.values()]
        ).values_list("creator_id", flat=True)
    )

    seen_ids: set[str] = set()
    serialized_clips: list[FeedClipSchema] = []
    for clip_id in window_ids:
        clip = clip_by_id.get(clip_id)
        if clip is None:
            continue
        cid = str(clip.id)
        if cid in seen_ids:
            continue
        resolved_video = resolve_cdn_video_url(clip.resolved_video_url, request=request)
        media_type, media_urls = resolve_clip_media_payload(clip)
        if media_type == "VIDEO" and not resolved_video:
            continue
        if media_type == "IMAGE" and not media_urls:
            continue
        seen_ids.add(cid)

        uploader_name = (
            (clip.creator.full_name or clip.creator.username)
            if clip.creator
            else clip.scholar_name
        )
        uploader_slug = (
            clip.creator.username
            if clip.creator
            else slugify_scholar_name(clip.scholar_name)
        )
        uploader_avatar = clean_avatar_url(clip.creator.avatar_url) if clip.creator else ""
        uploader_institute = (
            (clip.creator.institution or "").strip() if clip.creator else ""
        )
        speaker_citation = ""

        tags = (
            [str(t) for t in clip.topic_tags if str(t).strip()]
            if isinstance(clip.topic_tags, list)
            else []
        )
        is_creator_followed = clip.creator_id in followed_creator_ids

        serialized_clips.append(
            FeedClipSchema(
                id=cid,
                title=clip.title or clip.caption[:60],
                video_src=resolved_video,
                cdn_video_src=resolved_video,
                hls_url=resolve_cdn_hls_url(clip.resolved_hls_url, request=request),
                poster_url=resolve_cdn_poster_url(clip.resolved_poster_url),
                media_type=media_type,
                media_urls=media_urls,
                aspect_ratio=(clip.aspect_ratio or "9:16"),
                scholar=uploader_name,
                scholar_slug=uploader_slug,
                speaker_citation=speaker_citation,
                topic_label=(clip.category_label or clip.filter_key or "Tadabbur").split("•")[0].strip(),
                is_own_upload=bool(clip.creator_id == user.id),
                is_verified=bool(clip.creator and clip.creator.is_verified_creator),
                institute=uploader_institute,
                avatar=uploader_avatar,
                arabic_ayah=(clip.arabic_ayah or "").strip(),
                ayah_ref=(clip.quran_reference or "").strip(),
                caption=clip.caption,
                tags=tags,
                likes_count=clip.likes_count,
                comments_count=clip.comments_count,
                saves_count=clip.saves_count,
                reshares_count=getattr(clip, "reshares_count", 0),
                is_liked=cid in liked_clip_ids,
                is_saved=True,
                is_reshared=cid in reshared_clip_ids,
                is_following=is_creator_followed,
                duration_seconds=min(int(clip.duration_seconds or 30), max_cap),
                max_duration_seconds=max_cap,
            )
        )

    initial_index = 0
    if clean_focus:
        for idx, item in enumerate(serialized_clips):
            if item.id == clean_focus:
                initial_index = idx
                break

    return SavedWatchResponseSchema(
        collection_id=clean_col_id or None,
        collection_title=collection_title,
        total_count=total_count,
        initial_index=initial_index,
        clips=serialized_clips,
        cursor=start_idx,
        next_cursor=end_idx if end_idx < total_count else None,
        has_more=end_idx < total_count,
    )


@saved_router.post("/collections", response=SavedCollectionItemSchema)
@rate_limit("collection_create", limit=20, window_seconds=60)
def create_collection(request: HttpRequest, payload: CreateCollectionInput):
    """Protected Endpoint: Creates a new private collection folder in /saved (starts at 0 clips, zero fake thumbnails)."""
    user = require_authenticated_user(request)
    clean_title = payload.title.strip()
    if not clean_title:
        raise StructuredAPIError(
            status_code=400,
            code="INVALID_COLLECTION_TITLE",
            message="Please enter a collection title.",
            field_errors={"title": "Collection name cannot be blank."},
        )

    valid_categories = {c[0] for c in Collection.CategoryChoices.choices}
    clean_cat = payload.category.strip().lower()
    if clean_cat not in valid_categories:
        clean_cat = Collection.CategoryChoices.COLLECTIONS

    clean_reminder = payload.reminder_label.strip()
    has_reminder = bool(clean_reminder) or clean_cat == Collection.CategoryChoices.REMINDERS

    col = Collection.objects.create(
        owner=user,
        title=clean_title,
        category=clean_cat,
        reminder_label=clean_reminder or ("Daily 8:00 PM" if has_reminder else ""),
        reminder_enabled=has_reminder,
        is_private=True,
        clips_count=0,
        top_badge_icon="notifications"
        if has_reminder
        else ("favorite" if clean_cat == "duas" else "folder"),
        top_badge_filled=has_reminder or clean_cat == "duas",
        bottom_text=clean_reminder
        if clean_reminder
        else ("Daily 8:00 PM" if has_reminder else "Empty folder"),
        bottom_icon="alarm" if has_reminder else "",
        bottom_color_class="text-secondary font-medium"
        if has_reminder
        else (
            "text-tertiary font-medium"
            if clean_cat == "duas"
            else "text-on-surface-variant"
        ),
        thumbnails=[],
    )
    return _serialize_collection(col, request=request)


@saved_router.post("/collections/{collection_id}/clips/{clip_id}")
@rate_limit("collection_toggle_clip", limit=40, window_seconds=60)
def toggle_clip_in_collection(
    request: HttpRequest,
    collection_id: str,
    clip_id: str,
):
    """
    Protected Endpoint: Adds or removes an APPROVED clip inside a user's private Collection folder
    atomically, keeping `Clip.saves_count` exact even when removing the user's last save of that clip.
    """
    user = require_authenticated_user(request)
    col_uuid = _require_uuid(collection_id, "COLLECTION_NOT_FOUND", "Collection not found.")
    clip_uuid = _require_uuid(clip_id, "CLIP_NOT_FOUND", "Clip not found.")

    col = Collection.objects.filter(id=col_uuid, owner=user).first()
    if not col:
        raise StructuredAPIError(
            status_code=404,
            code="COLLECTION_NOT_FOUND",
            message="Collection not found.",
        )
    clip = Clip.objects.filter(
        id=clip_uuid,
        verification_status=Clip.VerificationStatus.APPROVED,
    ).first()
    if not clip:
        raise StructuredAPIError(
            status_code=404,
            code="CLIP_NOT_FOUND",
            message="Clip not found.",
        )

    with transaction.atomic():
        existing_in_col = SavedClip.objects.select_for_update().filter(
            user=user, clip=clip, collection=col
        ).first()
        if existing_in_col:
            existing_in_col.delete()
            in_collection = False
        else:
            try:
                with transaction.atomic():
                    SavedClip.objects.create(user=user, clip=clip, collection=col)
            except IntegrityError:
                pass
            in_collection = True
        live_saves = sync_clip_saves_count(clip.id)

    updated_col = _serialize_collection(col, request=request)
    return {
        "status": "ok",
        "in_collection": in_collection,
        "saves_count": live_saves,
        "collection": updated_col,
    }


@saved_router.delete("/collections/{collection_id}")
@rate_limit("collection_delete", limit=30, window_seconds=60)
def delete_collection(request, collection_id: str):
    """Protected Endpoint: Deletes a user's private collection folder (keeping bookmarked clips in general Saved)."""
    user = require_authenticated_user(request)
    col_uuid = _require_uuid(
        collection_id,
        "COLLECTION_NOT_FOUND",
        "Collection not found or already removed.",
    )
    col = Collection.objects.filter(id=col_uuid, owner=user).first()
    if not col:
        raise StructuredAPIError(
            status_code=404,
            code="COLLECTION_NOT_FOUND",
            message="Collection not found or already removed.",
        )
    # Keep clips bookmarked in general Saved (`collection=None`) before deleting folder
    with transaction.atomic():
        for sc in SavedClip.objects.filter(user=user, collection=col):
            if not SavedClip.objects.filter(
                user=user, clip_id=sc.clip_id, collection__isnull=True
            ).exists():
                sc.collection = None
                sc.save(update_fields=["collection"])
            else:
                sc.delete()
        col.delete()
    return {
        "status": "deleted",
        "collection_id": str(col_uuid),
    }


@saved_router.delete("/clips/{clip_id}")
@rate_limit("saved_clip_remove", limit=40, window_seconds=60)
def remove_saved_clip(request, clip_id: str):
    """Protected Endpoint: Removes a saved clip from the user's Saved Reels & all Collections atomically."""
    user = require_authenticated_user(request)
    clip_uuid = _require_uuid(
        clip_id,
        "SAVED_CLIP_NOT_FOUND",
        "Saved clip was not found in your bookmarks.",
    )
    with transaction.atomic():
        affected_col_ids = list(
            SavedClip.objects.filter(
                user=user, clip_id=clip_uuid, collection__isnull=False
            ).values_list("collection_id", flat=True)
        )
        deleted_count, _ = SavedClip.objects.filter(user=user, clip_id=clip_uuid).delete()
        if deleted_count == 0:
            raise StructuredAPIError(
                status_code=404,
                code="SAVED_CLIP_NOT_FOUND",
                message="Saved clip was not found in your bookmarks.",
            )
        live_saves = sync_clip_saves_count(clip_uuid)

    for col_id in affected_col_ids:
        col_obj = Collection.objects.filter(id=col_id, owner=user).first()
        if col_obj:
            _serialize_collection(col_obj)
    return {
        "status": "removed",
        "clip_id": str(clip_uuid),
        "saves_count": live_saves,
    }
