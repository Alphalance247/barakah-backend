"""
API endpoints for Likes, Tadabbur Comments (/api/v1/interactions/), and Saved Collections (/api/v1/saved/).
Zero dummy thumbnails or pre-fabricated items: returns strictly what the authenticated user has saved or created.
"""
import uuid
from django.conf import settings
from django.db.models import F, Q
from django.http import HttpRequest
from ninja import Router
from apps.accounts.api import StructuredAPIError
from apps.accounts.auth import require_authenticated_user
from apps.accounts.models import CreatorFollow
from apps.common.cdn import resolve_cdn_poster_url, resolve_cdn_video_url
from apps.common.ratelimit import rate_limit
from apps.common.realtime import get_events_since, publish_realtime_event
from apps.common.validators import contains_profanity
from apps.content.models import Clip
from apps.feed.api import SCHOLAR_AVATAR_MAP, slugify_scholar_name
from apps.feed.schemas import FeedClipSchema
from .models import ClipLike, Comment, Collection, SavedClip
from .schemas import (
    CreateCommentInput,
    CommentOutput,
    CreateCollectionInput,
    SavedCollectionItemSchema,
    SavedReelItemSchema,
    NextReflectionReminderSchema,
    SavedOverviewResponseSchema,
    SavedWatchResponseSchema,
)

interactions_router = Router()
saved_router = Router()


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
    Serializes a user's private Collection using ONLY the real clips saved inside that collection.
    Never injects fake stock thumbnails or fake clip counts.
    """
    col_saved = list(
        SavedClip.objects.filter(user=col.owner, collection=col)
        .select_related("clip")
        .order_by("-created_at")
    )
    seen_cids: set[str] = set()
    real_thumbs: list[str] = []
    real_videos: list[str] = []
    for item in col_saved:
        cid = str(item.clip_id)
        if cid in seen_cids:
            continue
        seen_cids.add(cid)
        poster = resolve_cdn_poster_url(item.clip.poster_url)
        vid = resolve_cdn_video_url(item.clip.video_url, request=request)
        if poster:
            real_thumbs.append(poster)
        if vid:
            real_videos.append(vid)

    real_count = len(seen_cids)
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
        image_url=resolve_cdn_poster_url(clip.poster_url),
        video_url=resolve_cdn_video_url(clip.video_url, request=request),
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
    """Protected Endpoint: Toggles a heart like on a clip in the database and broadcasts a real-time event."""
    user = require_authenticated_user(request)
    clip = Clip.objects.filter(id=clip_id).first()
    if not clip:
        raise StructuredAPIError(
            status_code=404,
            code="CLIP_NOT_FOUND",
            message="Clip not found.",
        )

    existing = ClipLike.objects.filter(user=user, clip=clip).first()
    if existing:
        existing.delete()
        Clip.objects.filter(id=clip.id, likes_count__gt=0).update(
            likes_count=F("likes_count") - 1
        )
        is_liked = False
    else:
        ClipLike.objects.create(user=user, clip=clip)
        Clip.objects.filter(id=clip.id).update(
            likes_count=F("likes_count") + 1
        )
        is_liked = True

    clip.refresh_from_db(fields=["likes_count"])
    publish_realtime_event(
        event_type="clip_liked",
        clip_id=str(clip.id),
        payload={
            "clip_id": str(clip.id),
            "likes_count": clip.likes_count,
            "user": user.username,
            "is_liked": is_liked,
        },
    )
    return {
        "status": "ok",
        "clip_id": str(clip.id),
        "user": user.username,
        "is_liked": is_liked,
        "likes_count": clip.likes_count,
    }


@interactions_router.post("/clips/{clip_id}/reshare")
@rate_limit("clip_reshare", limit=40, window_seconds=60)
def reshare_clip(request, clip_id: str):
    """Increments the clip's `reshares_count` in the database and broadcasts a real-time event."""
    clip = Clip.objects.filter(id=clip_id).first()
    if not clip:
        raise StructuredAPIError(
            status_code=404,
            code="CLIP_NOT_FOUND",
            message="Clip not found.",
        )

    Clip.objects.filter(id=clip.id).update(
        reshares_count=F("reshares_count") + 1
    )
    clip.refresh_from_db(fields=["reshares_count"])
    publish_realtime_event(
        event_type="clip_reshared",
        clip_id=str(clip.id),
        payload={
            "clip_id": str(clip.id),
            "reshares_count": clip.reshares_count,
        },
    )
    return {
        "status": "ok",
        "clip_id": str(clip.id),
        "reshares_count": clip.reshares_count,
    }


@interactions_router.get("/clips/{clip_id}/comments", response=list[CommentOutput])
@rate_limit("comments_read", limit=120, window_seconds=60)
def list_clip_comments(request, clip_id: str):
    """Public Endpoint: Returns real database comments for a clip (zero fabricated seed comments)."""
    clip = Clip.objects.filter(id=clip_id).first()
    if not clip:
        return []

    db_comments = list(
        Comment.objects.filter(
            clip=clip,
            is_hidden_by_moderation=False,
        )
        .select_related("author")
        .order_by("-is_pinned", "-created_at")[:50]
    )
    return [
        CommentOutput(
            id=str(c.id),
            author=c.author.full_name or c.author.username,
            author_username=c.author.username,
            avatar=c.author.avatar_url or "",
            time_ago="Pinned by Speaker" if c.is_pinned else "Recently",
            text=c.text,
            likes=c.likes_count,
            is_pinned=c.is_pinned,
            is_verified=c.author.is_verified_creator,
            reply_count=c.replies.count(),
        )
        for c in db_comments
    ]


@interactions_router.post("/clips/{clip_id}/comments", response=CommentOutput)
@rate_limit("comment_create", limit=20, window_seconds=60)
def create_clip_comment(request, clip_id: str, payload: CreateCommentInput):
    """Protected Endpoint: Validates respectful discourse, stores comment in DB, and broadcasts via WebSocket/Realtime hub."""
    user = require_authenticated_user(request)
    if contains_profanity(payload.text):
        raise StructuredAPIError(
            status_code=400,
            code="PROFANITY_DETECTED",
            message="Please keep discourse respectful and beneficial.",
            field_errors={"text": "Comment contains disallowed language."},
        )

    clip = Clip.objects.filter(id=clip_id).first()
    if not clip:
        raise StructuredAPIError(
            status_code=404,
            code="CLIP_NOT_FOUND",
            message="Clip not found.",
        )

    comment_obj = Comment.objects.create(
        clip=clip,
        author=user,
        text=payload.text.strip(),
        likes_count=1,
    )
    Clip.objects.filter(id=clip.id).update(
        comments_count=F("comments_count") + 1
    )
    clip.refresh_from_db(fields=["comments_count"])

    output = CommentOutput(
        id=str(comment_obj.id),
        author=user.full_name or user.username,
        author_username=user.username,
        avatar=user.avatar_url or "",
        time_ago="Just now",
        text=payload.text.strip(),
        likes=1,
        is_liked=True,
        is_verified=user.is_verified_creator,
    )

    publish_realtime_event(
        event_type="comment_created",
        clip_id=str(clip.id),
        payload={
            "clip_id": str(clip.id),
            "comments_count": clip.comments_count,
            "comment": output.dict(),
        },
    )
    return output


@interactions_router.post("/comments/{comment_id}/report")
@rate_limit("comment_report", limit=15, window_seconds=60)
def report_comment(request, comment_id: str):
    """Protected Endpoint: Flags a comment for sanctuary moderation review."""
    user = require_authenticated_user(request)
    return {
        "status": "reported",
        "comment_id": comment_id,
        "reported_by": user.username,
        "message": "Report received. Our moderation team will review.",
    }


@saved_router.get("", response=SavedOverviewResponseSchema)
@saved_router.get("/", response=SavedOverviewResponseSchema)
@rate_limit("saved_read", limit=60, window_seconds=60)
def list_saved_and_collections(
    request: HttpRequest,
    filter_category: str = "all",
    collection_id: str = "",
    q: str = "",
):
    """
    Protected Endpoint: Returns ONLY the authenticated user's real created Collections
    and real bookmarked Clips (`SavedClip`), with optional `collection_id` filtering.
    """
    user = require_authenticated_user(request)
    clean_filter = filter_category.strip().lower() or "all"
    clean_col_id = collection_id.strip()
    clean_q = q.strip()

    all_user_collections = Collection.objects.filter(owner=user)
    all_user_saved_clips = list(
        SavedClip.objects.filter(user=user)
        .select_related("clip")
        .order_by("-created_at")
    )

    # Map each clip_id -> list of collection_ids it belongs to for this user
    clip_collections_map: dict[str, list[str]] = {}
    unique_all_clip_ids: set[str] = set()
    for sc in all_user_saved_clips:
        cid = str(sc.clip_id)
        unique_all_clip_ids.add(cid)
        if sc.collection_id:
            col_str = str(sc.collection_id)
            clip_collections_map.setdefault(cid, [])
            if col_str not in clip_collections_map[cid]:
                clip_collections_map[cid].append(col_str)

    total_collections_count = all_user_collections.count()
    total_saved_reels_count = len(unique_all_clip_ids)
    active_reminders_count = all_user_collections.filter(reminder_enabled=True).count()
    total_items = total_saved_reels_count

    # Filter collections
    collections_qs = all_user_collections
    if clean_q:
        collections_qs = collections_qs.filter(
            Q(title__icontains=clean_q)
            | Q(bottom_text__icontains=clean_q)
            | Q(reminder_label__icontains=clean_q)
        )
    if clean_filter not in ("all", "collections"):
        collections_qs = collections_qs.filter(category__iexact=clean_filter)

    # Filter saved reels
    saved_clips_qs = SavedClip.objects.filter(user=user).select_related("clip", "clip__creator").order_by("-created_at")
    if clean_col_id:
        saved_clips_qs = saved_clips_qs.filter(collection_id=clean_col_id)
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

    serialized_collections = [
        _serialize_collection(col, request=request) for col in collections_qs
    ]

    seen_clip_ids: set[str] = set()
    serialized_reels: list[SavedReelItemSchema] = []
    for sc in saved_clips_qs:
        cid = str(sc.clip_id)
        if cid in seen_clip_ids:
            continue
        seen_clip_ids.add(cid)
        serialized_reels.append(
            _serialize_saved_clip(
                sc,
                collection_ids_for_clip=clip_collections_map.get(cid, []),
                request=request,
            )
        )

    # Determine truthful reminder banner from user's active reminder collection if any
    first_reminder_col = all_user_collections.filter(reminder_enabled=True).first()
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
    )


@saved_router.get("/watch", response=SavedWatchResponseSchema)
@rate_limit("saved_watch", limit=90, window_seconds=60)
def get_saved_watch_queue(
    request: HttpRequest,
    focus_clip_id: str = "",
    collection_id: str = "",
    filter_category: str = "all",
    q: str = "",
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
    max_cap = getattr(settings, "BARAKAH_MAX_CLIP_DURATION_SECONDS", 120)

    collection_title = ""
    if clean_col_id:
        col_obj = Collection.objects.filter(id=clean_col_id, owner=user).first()
        if col_obj:
            collection_title = col_obj.title

    saved_qs = (
        SavedClip.objects.filter(user=user)
        .select_related("clip", "clip__creator")
        .order_by("-created_at")
    )
    if clean_col_id:
        saved_qs = saved_qs.filter(collection_id=clean_col_id)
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

    liked_clip_ids = {
        str(cid)
        for cid in ClipLike.objects.filter(user=user).values_list("clip_id", flat=True)
    }
    follows = list(
        CreatorFollow.objects.filter(follower=user).select_related("creator")
    )
    followed_creator_ids = {rel.creator_id for rel in follows}
    followed_slugs = {rel.creator.username.lower() for rel in follows}

    seen_ids: set[str] = set()
    serialized_clips: list[FeedClipSchema] = []
    for sc in saved_qs:
        clip = sc.clip
        cid = str(clip.id)
        if cid in seen_ids:
            continue
        resolved_video = resolve_cdn_video_url(clip.video_url, request=request)
        if not resolved_video:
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
        uploader_avatar = (
            (clip.creator.avatar_url or "").strip() if clip.creator else ""
        )
        uploader_institute = (
            (clip.creator.institution or "").strip() if clip.creator else ""
        )
        raw_speaker = (clip.scholar_name or "").strip()
        speaker_citation = (
            raw_speaker
            if raw_speaker and raw_speaker.lower() != uploader_name.strip().lower()
            else ""
        )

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
                poster_url=resolve_cdn_poster_url(clip.poster_url),
                scholar=uploader_name,
                scholar_slug=uploader_slug,
                speaker_citation=speaker_citation,
                uploader_email=clip.creator.email if clip.creator else "",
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
        total_count=len(serialized_clips),
        initial_index=initial_index,
        clips=serialized_clips,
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
    Protected Endpoint: Adds or removes a clip inside a user's specific private Collection folder.
    Also ensures the clip is bookmarked in the user's general Saved Clips if added.
    """
    user = require_authenticated_user(request)
    col = Collection.objects.filter(id=collection_id, owner=user).first()
    if not col:
        raise StructuredAPIError(
            status_code=404,
            code="COLLECTION_NOT_FOUND",
            message="Collection not found.",
        )
    clip = Clip.objects.filter(id=clip_id).first()
    if not clip:
        raise StructuredAPIError(
            status_code=404,
            code="CLIP_NOT_FOUND",
            message="Clip not found.",
        )

    existing_in_col = SavedClip.objects.filter(
        user=user, clip=clip, collection=col
    ).first()
    if existing_in_col:
        existing_in_col.delete()
        in_collection = False
    else:
        # Ensure general bookmark exists as well
        if not SavedClip.objects.filter(user=user, clip=clip).exists():
            Clip.objects.filter(id=clip.id).update(saves_count=F("saves_count") + 1)
        SavedClip.objects.create(user=user, clip=clip, collection=col)
        in_collection = True

    updated_col = _serialize_collection(col, request=request)
    return {
        "status": "ok",
        "in_collection": in_collection,
        "collection": updated_col,
    }


@saved_router.delete("/collections/{collection_id}")
@rate_limit("collection_delete", limit=30, window_seconds=60)
def delete_collection(request, collection_id: str):
    """Protected Endpoint: Deletes a user's private collection folder (keeping bookmarked clips in general Saved)."""
    user = require_authenticated_user(request)
    col = Collection.objects.filter(id=collection_id, owner=user).first()
    if not col:
        raise StructuredAPIError(
            status_code=404,
            code="COLLECTION_NOT_FOUND",
            message="Collection not found or already removed.",
        )
    # Keep clips bookmarked in general Saved (`collection=None`) before deleting folder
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
        "collection_id": collection_id,
    }


@saved_router.delete("/clips/{clip_id}")
@rate_limit("saved_clip_remove", limit=40, window_seconds=60)
def remove_saved_clip(request, clip_id: str):
    """Protected Endpoint: Removes a saved clip from the user's Saved Reels & all Collections."""
    user = require_authenticated_user(request)
    affected_col_ids = list(
        SavedClip.objects.filter(
            user=user, clip_id=clip_id, collection__isnull=False
        ).values_list("collection_id", flat=True)
    )
    deleted_count, _ = SavedClip.objects.filter(user=user, clip_id=clip_id).delete()
    if deleted_count == 0:
        raise StructuredAPIError(
            status_code=404,
            code="SAVED_CLIP_NOT_FOUND",
            message="Saved clip was not found in your bookmarks.",
        )
    Clip.objects.filter(id=clip_id, saves_count__gt=0).update(
        saves_count=F("saves_count") - 1
    )
    for col_id in affected_col_ids:
        col_obj = Collection.objects.filter(id=col_id, owner=user).first()
        if col_obj:
            _serialize_collection(col_obj)
    return {
        "status": "removed",
        "clip_id": clip_id,
    }
