"""
Database-backed API endpoints for 2-Step Content Upload (/api/v1/content/)
and Topic Library Discovery, Filtering & Sorting (/api/v1/library/).
"""
import re
import uuid
from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.storage import default_storage
from django.db import IntegrityError, transaction
from django.db.models import F, Q, QuerySet
from django.http import HttpRequest
from django.utils import timezone
from ninja import File, Router, UploadedFile
from apps.accounts.api import StructuredAPIError
from apps.accounts.auth import get_optional_user, require_authenticated_user
from apps.accounts.models import CreatorFollow
from apps.common.cdn import resolve_cdn_poster_url, resolve_cdn_video_url
from apps.common.ratelimit import rate_limit
from apps.common.validators import (
    MAX_UPLOAD_FILE_BYTES,
    clean_avatar_url,
    parse_uuid_or_none,
    validate_uploaded_media,
)
from apps.feed.api import slugify_scholar_name
from apps.feed.schemas import FeedClipSchema
from apps.interactions.models import ClipLike, ClipReshare, Collection, SavedClip
from .models import Clip, ClipMediaAsset
from .schemas import (
    SubmitClipInput,
    SubmitClipOutput,
    LibraryResponseSchema,
    LibraryPopularClipSchema,
    LibraryExploreClipSchema,
    PopularThisWeekClipSchema,
    PopularThisWeekResponseSchema,
    LibraryWatchResponseSchema,
)

content_router = Router()
library_router = Router()


def _format_duration_mmss(seconds: int) -> str:
    mins = max(0, seconds) // 60
    secs = max(0, seconds) % 60
    return f"{mins}:{secs:02d}"


def _format_compact_views(views: int) -> str:
    if views >= 1_000_000:
        return f"{views / 1_000_000:.1f}M"
    if views >= 1_000:
        val = views / 1_000
        return f"{int(val)}K" if val >= 100 else f"{val:.1f}K".replace(".0K", "K")
    return str(views)


def _slugify_speaker(name: str) -> str:
    return slugify_scholar_name(name)


def _apply_library_filters_and_sort(
    qs: QuerySet[Clip],
    q: str,
    filter_key: str,
    sort_by: str,
) -> QuerySet[Clip]:
    # 1. Text search across title, caption, scholar, category, Quran reference, or filter key
    clean_q = q.strip()
    if clean_q:
        qs = qs.filter(
            Q(title__icontains=clean_q)
            | Q(caption__icontains=clean_q)
            | Q(scholar_name__icontains=clean_q)
            | Q(category_label__icontains=clean_q)
            | Q(quran_reference__icontains=clean_q)
            | Q(filter_key__icontains=clean_q)
        )

    # 2. Category / Short Clip Filters
    clean_filter = filter_key.strip().lower()
    if clean_filter and clean_filter != "all":
        if clean_filter == "clips":
            # Short Clips filter: Vertical Reels <= 120s (2 minutes)
            qs = qs.filter(format=Clip.FormatChoices.REEL, duration_seconds__lte=120)
        elif clean_filter == "under_60s":
            # Quick < 1 min short clips
            qs = qs.filter(duration_seconds__lte=60)
        else:
            qs = qs.filter(filter_key__iexact=clean_filter)

    # 3. Sort Order
    clean_sort = sort_by.strip().lower()
    if clean_sort == "recent":
        qs = qs.order_by("-created_at")
    elif clean_sort == "popular":
        qs = qs.order_by("-views_count", "-likes_count")
    elif clean_sort == "most_saved":
        qs = qs.order_by("-saves_count", "-views_count")
    elif clean_sort == "shortest":
        qs = qs.order_by("duration_seconds", "-views_count")
    else:
        qs = qs.order_by("-created_at")

    return qs


@content_router.post("/upload-media")
@rate_limit("content_upload_media", limit=15, window_seconds=60)
def upload_clip_media(request: HttpRequest, file: UploadedFile = File(...)):
    """
    Protected Multipart Endpoint: Validates real binary contents (Pillow image decode / MP4-MOV-WebM
    magic bytes) and the 50 MB size limit, stores via Django `default_storage` (S3 + CloudFront
    when configured, or local MEDIA_ROOT in dev), and returns `default_storage.url(...)`.
    """
    require_authenticated_user(request)
    try:
        media_kind, canonical_ext = validate_uploaded_media(
            file,
            allowed_kinds=("image", "video"),
            max_bytes=MAX_UPLOAD_FILE_BYTES,
        )
    except DjangoValidationError as exc:
        msg = exc.messages[0] if getattr(exc, "messages", None) else str(exc)
        raise StructuredAPIError(
            status_code=400,
            code="INVALID_MEDIA_UPLOAD",
            message=msg,
            field_errors={"file": msg},
        ) from exc

    now = timezone.now()
    rel_path = f"uploads/clips/{now.year}/{now.month:02d}/{uuid.uuid4().hex}{canonical_ext}"
    saved_key = default_storage.save(rel_path, file)
    storage_url = default_storage.url(saved_key)
    resolved_url = (
        request.build_absolute_uri(storage_url)
        if storage_url.startswith("/")
        else storage_url
    )

    return {
        "status": "uploaded",
        "url": resolved_url,
        "storage_key": saved_key,
        "media_type": media_kind,
        "size_bytes": int(getattr(file, "size", 0) or 0),
    }


@content_router.post("/submit", response=SubmitClipOutput)
@rate_limit("content_submit", limit=15, window_seconds=60)
def submit_clip_for_verification(request, payload: SubmitClipInput):
    """
    Protected Endpoint: Receives the 2-step upload submission (Media Picker + Islamic Context & References),
    stores it in the database under the authenticated user, and places it into the Sacred Verification queue.
    """
    user = require_authenticated_user(request)
    first_topic = (payload.topics[0] if payload.topics else "quran").lower()
    filter_key = "quran"
    for candidate in ("prayer", "duas", "akhlaq", "seerah", "tazkiyah", "quran"):
        if candidate in first_topic:
            filter_key = candidate
            break

    clean_scholar = payload.scholar_name.strip() or (user.full_name or user.username)
    clip = Clip.objects.create(
        creator=user,
        format=Clip.FormatChoices.LECTURE_URL
        if payload.format == "LECTURE URL"
        else (
            Clip.FormatChoices.POST
            if payload.format == "POST"
            else Clip.FormatChoices.REEL
        ),
        aspect_ratio=payload.aspect_ratio,
        title=payload.caption[:75],
        caption=payload.caption,
        duration_seconds=min(payload.duration_seconds, 120),
        video_url=payload.video_url.strip(),
        poster_url=payload.poster_url.strip(),
        lecture_source_url=payload.lecture_url,
        filter_key=filter_key,
        category_label=payload.topics[0] if payload.topics else "Tadabbur",
        topic_tags=payload.topics,
        scholar_name=clean_scholar,
        quran_reference=payload.quran_reference,
        audio_track=payload.audio_track,
        location_name=payload.location_name,
        allow_tadabbur=payload.allow_tadabbur,
        share_global_explore=payload.share_global_explore,
        ai_audio_transcription=payload.ai_audio_transcription,
        verification_status=Clip.VerificationStatus.PENDING,
    )

    clean_storage_key = payload.storage_key.strip()
    if clean_storage_key and default_storage.exists(clean_storage_key):
        asset_type = (
            ClipMediaAsset.MediaType.IMAGE
            if clip.format == Clip.FormatChoices.POST and not clip.video_url
            else ClipMediaAsset.MediaType.VIDEO
        )
        asset = ClipMediaAsset.objects.create(
            clip=clip,
            file=clean_storage_key,
            media_type=asset_type,
            duration_formatted=_format_duration_mmss(clip.duration_seconds),
        )
        # Attach directly to Clip.video_file / poster_image so Django Admin & APIs use `clip.video_file.url`
        if asset_type == ClipMediaAsset.MediaType.VIDEO:
            clip.video_file = clean_storage_key
            clip.save()
        else:
            clip.poster_image = clean_storage_key
            clip.save()

    return SubmitClipOutput(
        submission_id=str(clip.id),
        verification_status=clip.verification_status,
        estimated_verification_time="~2 mins",
        message="JazakAllahu Khayran! Your reflection is undergoing Automated Sacred Verification.",
    )


@library_router.get("", response=LibraryResponseSchema)
@library_router.get("/", response=LibraryResponseSchema)
@rate_limit("library_read", limit=120, window_seconds=60)
def list_library_content(
    request,
    q: str = "",
    topic: str = "all",
    sort_by: str = "recent",
    limit: int = 30,
    offset: int = 0,
):
    """
    Returns curated 'Popular this week' clips and paginated 'Explore Clips' short reels grid
    from the database with real-time search, topic filtering, and sort orders.
    """
    safe_limit = max(1, min(int(limit), 60))
    safe_offset = max(0, int(offset))
    user = get_optional_user(request)
    saved_clip_ids: set[str] = set()
    if user:
        saved_clip_ids = {
            str(cid)
            for cid in SavedClip.objects.filter(user=user).values_list(
                "clip_id", flat=True
            )
        }

    base_approved = Clip.objects.filter(
        verification_status=Clip.VerificationStatus.APPROVED
    ).select_related("creator")

    # 1. Popular This Week query (bounded)
    popular_base = _apply_library_filters_and_sort(
        base_approved.filter(is_popular_this_week=True),
        q=q,
        filter_key=topic,
        sort_by=sort_by if sort_by != "recent" else "popular",
    )
    total_popular_count = popular_base.count()
    popular_qs = popular_base[:20]

    # 2. Explore Short Clips query (paginated)
    explore_base = _apply_library_filters_and_sort(
        base_approved,
        q=q,
        filter_key=topic,
        sort_by=sort_by,
    )
    total_explore_count = explore_base.count()
    explore_qs = explore_base[safe_offset : safe_offset + safe_limit]

    popular_items = [
        LibraryPopularClipSchema(
            id=str(c.id),
            filter_key=c.filter_key,
            category=c.category_label or "Spiritual Growth",
            title=c.title or c.caption[:60],
            speaker=(c.creator.full_name or c.creator.username)
            if c.creator
            else c.scholar_name,
            speaker_slug=c.creator.username
            if c.creator
            else _slugify_speaker(c.scholar_name),
            speaker_citation=(
                c.scholar_name.strip()
                if c.scholar_name
                and c.creator
                and c.scholar_name.strip().lower()
                != (c.creator.full_name or c.creator.username).strip().lower()
                else ""
            ),
            duration=_format_duration_mmss(c.duration_seconds),
            duration_seconds=c.duration_seconds,
            views=_format_compact_views(c.views_count),
            views_count=c.views_count,
            saves_count=c.saves_count,
            image_url=resolve_cdn_poster_url(c.resolved_poster_url),
            video_url=resolve_cdn_video_url(c.resolved_video_url, request=request),
            is_saved=str(c.id) in saved_clip_ids,
            created_at_iso=c.created_at.isoformat(),
        )
        for c in popular_qs
    ]

    explore_items = [
        LibraryExploreClipSchema(
            id=str(c.id),
            filter_key=c.filter_key,
            category=c.category_label or "Tadabbur",
            title=c.title or c.caption[:60],
            speaker=(c.creator.full_name or c.creator.username)
            if c.creator
            else c.scholar_name,
            speaker_slug=c.creator.username
            if c.creator
            else _slugify_speaker(c.scholar_name),
            speaker_citation=(
                c.scholar_name.strip()
                if c.scholar_name
                and c.creator
                and c.scholar_name.strip().lower()
                != (c.creator.full_name or c.creator.username).strip().lower()
                else ""
            ),
            duration=_format_duration_mmss(c.duration_seconds),
            duration_seconds=c.duration_seconds,
            views=_format_compact_views(c.views_count),
            views_count=c.views_count,
            saves_count=c.saves_count,
            alt=f"{c.title} uploaded by {c.creator.full_name if c.creator else c.scholar_name}",
            image_url=resolve_cdn_poster_url(c.resolved_poster_url),
            video_url=resolve_cdn_video_url(c.resolved_video_url, request=request),
            is_saved=str(c.id) in saved_clip_ids,
            created_at_iso=c.created_at.isoformat(),
        )
        for c in explore_qs
    ]

    return LibraryResponseSchema(
        query=q,
        active_filter=topic,
        sort_by=sort_by,
        total_popular_count=total_popular_count,
        total_explore_count=total_explore_count,
        curated_and_verified=True,
        popular_clips=popular_items,
        explore_clips=explore_items,
    )


@library_router.post("/clips/{clip_id}/bookmark")
@rate_limit("library_bookmark", limit=40, window_seconds=60)
def toggle_library_clip_bookmark(request, clip_id: str):
    """
    Protected Endpoint: Toggles saving/bookmarking an APPROVED clip atomically.
    Safe against concurrent double taps and keeps `saves_count` and collection counts exact.
    """
    user = require_authenticated_user(request)
    clip_uuid = parse_uuid_or_none(clip_id)
    if clip_uuid is None:
        raise StructuredAPIError(
            status_code=404,
            code="CLIP_NOT_FOUND",
            message="Could not find the requested clip.",
        )

    clip = Clip.objects.filter(
        id=clip_uuid,
        verification_status=Clip.VerificationStatus.APPROVED,
    ).first()
    if not clip:
        raise StructuredAPIError(
            status_code=404,
            code="CLIP_NOT_FOUND",
            message="Could not find the requested clip.",
        )

    with transaction.atomic():
        existing_qs = SavedClip.objects.select_for_update().filter(user=user, clip=clip)
        if existing_qs.exists():
            affected_col_ids = list(
                existing_qs.filter(collection__isnull=False).values_list(
                    "collection_id", flat=True
                )
            )
            existing_qs.delete()
            for col_id in set(affected_col_ids):
                real_col_count = (
                    SavedClip.objects.filter(user=user, collection_id=col_id)
                    .values("clip_id")
                    .distinct()
                    .count()
                )
                Collection.objects.filter(id=col_id, owner=user).update(
                    clips_count=real_col_count
                )
            is_saved = False
        else:
            try:
                with transaction.atomic():
                    SavedClip.objects.create(user=user, clip=clip, collection=None)
            except IntegrityError:
                pass
            is_saved = True

        live_saves = (
            SavedClip.objects.filter(clip_id=clip.id)
            .values("user_id")
            .distinct()
            .count()
        )
        Clip.objects.filter(id=clip.id).update(saves_count=live_saves)

    return {
        "status": "ok",
        "clip_id": str(clip.id),
        "is_saved": is_saved,
        "saves_count": live_saves,
    }


def _resolve_popular_week_category(clip: Clip) -> str:
    key = (clip.filter_key or "").lower()
    cat = (clip.category_label or "").lower()
    if key in ("duas", "adhkar") or "adhkar" in cat or "dua" in cat:
        return "adhkar"
    if key in ("quran", "tafsir") or "tafsir" in cat or "quran" in cat or "surah" in clip.title.lower():
        return "tafsir"
    if key in ("family", "seerah") or "family" in cat or "home" in clip.title.lower():
        return "family"
    return "heart"


@library_router.get("/popular", response=PopularThisWeekResponseSchema)
@library_router.get("/popular/", response=PopularThisWeekResponseSchema)
@rate_limit("library_popular_read", limit=120, window_seconds=60)
def list_popular_this_week(
    request,
    category: str = "all",
    sort_by: str = "most_saved",
    q: str = "",
):
    """
    Returns the dedicated 'Popular This Week' 2-column catalog screen (/library/popular),
    supporting category filters ('all', 'adhkar', 'tafsir', 'family', 'heart') and
    sort toggle ('most_saved', 'latest').
    """
    user = get_optional_user(request)
    saved_clip_ids: set[str] = set()
    if user:
        saved_clip_ids = {
            str(cid)
            for cid in SavedClip.objects.filter(user=user).values_list(
                "clip_id", flat=True
            )
        }

    qs = Clip.objects.filter(
        verification_status=Clip.VerificationStatus.APPROVED,
        is_popular_this_week=True,
    ).select_related("creator")

    clean_q = q.strip()
    if clean_q:
        qs = qs.filter(
            Q(title__icontains=clean_q)
            | Q(caption__icontains=clean_q)
            | Q(scholar_name__icontains=clean_q)
            | Q(category_label__icontains=clean_q)
        )

    clean_sort = sort_by.strip().lower()
    if clean_sort == "latest":
        qs = qs.order_by("-created_at")
    else:
        clean_sort = "most_saved"
        qs = qs.order_by("-saves_count", "-views_count")

    all_popular = list(qs)
    top_saved_clip_id: str | None = None
    if all_popular:
        most_saved_clip = max(all_popular, key=lambda c: (c.saves_count, c.views_count))
        top_saved_clip_id = str(most_saved_clip.id)

    clean_cat = category.strip().lower() or "all"
    serialized_clips: list[PopularThisWeekClipSchema] = []

    for clip in all_popular:
        resolved_cat = _resolve_popular_week_category(clip)
        if clean_cat != "all" and resolved_cat != clean_cat:
            continue

        is_top_saved = str(clip.id) == top_saved_clip_id
        badge_label = (
            "#1 Most Saved"
            if is_top_saved
            else (clip.category_label or resolved_cat.capitalize())
        )
        serialized_clips.append(
            PopularThisWeekClipSchema(
                id=str(clip.id),
                filter_category=resolved_cat,
                badge_label=badge_label,
                is_top_saved=is_top_saved,
                title=clip.title or clip.caption[:60],
                speaker=(clip.creator.full_name or clip.creator.username)
                if clip.creator
                else clip.scholar_name,
                speaker_slug=clip.creator.username
                if clip.creator
                else _slugify_speaker(clip.scholar_name),
                speaker_citation=(
                    clip.scholar_name.strip()
                    if clip.scholar_name
                    and clip.creator
                    and clip.scholar_name.strip().lower()
                    != (clip.creator.full_name or clip.creator.username).strip().lower()
                    else ""
                ),
                duration=_format_duration_mmss(clip.duration_seconds),
                duration_seconds=clip.duration_seconds,
                views=f"{_format_compact_views(clip.views_count)} views",
                views_count=clip.views_count,
                saves_count=clip.saves_count,
                image_url=resolve_cdn_poster_url(clip.resolved_poster_url),
                video_url=resolve_cdn_video_url(clip.resolved_video_url, request=request),
                is_saved=str(clip.id) in saved_clip_ids,
                created_at_iso=clip.created_at.isoformat(),
            )
        )

    return PopularThisWeekResponseSchema(
        category=clean_cat,
        sort_by=clean_sort,
        total_count=len(serialized_clips),
        period_label="Past 7 Days",
        verified_authentic=True,
        clips=serialized_clips,
    )


LIBRARY_TOPIC_LABELS = {
    "all": "Library",
    "clips": "Short Clips",
    "duas": "Duas",
    "quran": "Quran & Tafsir",
    "prayer": "Prayer (Salah)",
    "akhlaq": "Character (Akhlaq)",
    "seerah": "Seerah & Sunnah",
    "tazkiyah": "Tazkiyah",
}

POPULAR_CATEGORY_LABELS = {
    "all": "Popular This Week",
    "adhkar": "Popular • Daily Adhkar",
    "tafsir": "Popular • Quran Tafsir",
    "family": "Popular • Family",
    "heart": "Popular • Heart & Mind",
}


@library_router.get("/watch", response=LibraryWatchResponseSchema)
@rate_limit("library_watch_read", limit=120, window_seconds=60)
def get_library_watch_queue(
    request: HttpRequest,
    focus_clip_id: str = "",
    source: str = "explore",
    topic: str = "all",
    category: str = "all",
    sort_by: str = "recent",
    q: str = "",
):
    """
    Public/Optional-Auth Endpoint: Returns the topic/search/popular Library queue as playable `FeedClipSchema`
    items for `/library/watch`. 100% exempt from `DailyWatchSession` ("Bookshelf Mode") so intentional study
    in `/library` and `/library/popular` plays freely without counting toward or getting cut off by daily feed limits.
    """
    user = get_optional_user(request)
    clean_focus = focus_clip_id.strip()
    clean_source = source.strip().lower() or "explore"
    clean_topic = topic.strip().lower() or "all"
    clean_cat = category.strip().lower() or "all"
    clean_sort = sort_by.strip().lower() or "recent"
    clean_q = q.strip()
    max_cap = getattr(settings, "BARAKAH_MAX_CLIP_DURATION_SECONDS", 120)

    liked_clip_ids: set[str] = set()
    saved_clip_ids: set[str] = set()
    reshared_clip_ids: set[str] = set()
    followed_creator_ids: set = set()

    if user:
        liked_clip_ids = {
            str(cid)
            for cid in ClipLike.objects.filter(user=user).values_list("clip_id", flat=True)
        }
        saved_clip_ids = {
            str(cid)
            for cid in SavedClip.objects.filter(user=user).values_list("clip_id", flat=True)
        }
        reshared_clip_ids = {
            str(cid)
            for cid in ClipReshare.objects.filter(user=user).values_list("clip_id", flat=True)
        }
        follows = list(
            CreatorFollow.objects.filter(follower=user).select_related("creator")
        )
        followed_creator_ids = {rel.creator_id for rel in follows}

    base_approved = (
        Clip.objects.filter(verification_status=Clip.VerificationStatus.APPROVED)
        .exclude(video_url="")
        .select_related("creator")
    )

    if clean_source == "popular_page":
        back_href = "/library/popular"
        context_title = POPULAR_CATEGORY_LABELS.get(clean_cat, "Popular This Week")
        pop_qs = base_approved.filter(is_popular_this_week=True)
        if clean_q:
            pop_qs = pop_qs.filter(
                Q(title__icontains=clean_q)
                | Q(caption__icontains=clean_q)
                | Q(scholar_name__icontains=clean_q)
                | Q(category_label__icontains=clean_q)
            )
        pop_qs = (
            pop_qs.order_by("-created_at")
            if clean_sort == "latest"
            else pop_qs.order_by("-saves_count", "-views_count")
        )
        candidate_clips = [
            c
            for c in pop_qs
            if clean_cat == "all" or _resolve_popular_week_category(c) == clean_cat
        ]
    elif clean_source == "popular_row":
        back_href = "/library"
        topic_label = LIBRARY_TOPIC_LABELS.get(clean_topic, "Library")
        context_title = (
            f"Popular • {topic_label}" if clean_topic != "all" else "Popular this week"
        )
        candidate_clips = list(
            _apply_library_filters_and_sort(
                base_approved.filter(is_popular_this_week=True),
                q=clean_q,
                filter_key=clean_topic,
                sort_by="popular",
            )
        )
    else:
        back_href = "/library"
        if clean_q:
            context_title = f'Search: "{clean_q}"'
        else:
            context_title = LIBRARY_TOPIC_LABELS.get(clean_topic, "Library")
        candidate_clips = list(
            _apply_library_filters_and_sort(
                base_approved,
                q=clean_q,
                filter_key=clean_topic,
                sort_by=clean_sort,
            )
        )

    # Ensure `focus_clip_id` is always included even if filters changed
    focus_uuid = parse_uuid_or_none(clean_focus) if clean_focus else None
    if focus_uuid and not any(str(c.id) == str(focus_uuid) for c in candidate_clips):
        focused_clip = base_approved.filter(id=focus_uuid).first()
        if focused_clip:
            candidate_clips = [focused_clip] + candidate_clips

    seen_ids: set[str] = set()
    serialized_clips: list[FeedClipSchema] = []
    for clip in candidate_clips:
        cid = str(clip.id)
        if cid in seen_ids:
            continue
        resolved_video = resolve_cdn_video_url(clip.resolved_video_url, request=request)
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
        uploader_avatar = clean_avatar_url(clip.creator.avatar_url) if clip.creator else ""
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
                poster_url=resolve_cdn_poster_url(clip.resolved_poster_url),
                scholar=uploader_name,
                scholar_slug=uploader_slug,
                speaker_citation=speaker_citation,
                topic_label=(clip.category_label or clip.filter_key or "Tadabbur").split("•")[0].strip(),
                is_own_upload=bool(user and clip.creator_id == user.id),
                is_verified=bool(
                    clip.verification_status == Clip.VerificationStatus.APPROVED
                    and ((clip.creator and clip.creator.is_verified_creator) or clip.verified_at is not None)
                ),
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
                is_saved=cid in saved_clip_ids,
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

    return LibraryWatchResponseSchema(
        source=clean_source,
        context_title=context_title,
        back_href=back_href,
        total_count=len(serialized_clips),
        initial_index=initial_index,
        clips=serialized_clips,
    )
