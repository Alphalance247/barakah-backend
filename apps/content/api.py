"""
Database-backed API endpoints for 2-Step Content Upload (/api/v1/content/)
and Topic Library Discovery, Filtering & Sorting (/api/v1/library/).
"""
import re
from django.db.models import F, Q, QuerySet
from ninja import Router
from apps.accounts.api import StructuredAPIError
from apps.accounts.auth import get_optional_user, require_authenticated_user
from apps.common.ratelimit import rate_limit
from apps.interactions.models import SavedClip
from .models import Clip
from .schemas import (
    SubmitClipInput,
    SubmitClipOutput,
    LibraryResponseSchema,
    LibraryPopularClipSchema,
    LibraryExploreClipSchema,
    AdhkarAudioDrawerSchema,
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
    normalized = name.lower()
    if "omar farooq" in normalized:
        return "dr-omar-farooq"
    if "omar sulaiman" in normalized or "omar suleiman" in normalized:
        return "sh-omar-sulaiman"
    if "bilal" in normalized:
        return "ustadh-bilal-ismail"
    if "haifaa" in normalized:
        return "dr-haifaa-younis"
    if "menk" in normalized:
        return "mufti-menk"
    if "nouman" in normalized:
        return "ustadh-nouman-ali-khan"
    return re.sub(r"[^a-z0-9]+", "-", normalized).strip("-") or "dr-omar-farooq"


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
            # Short Clips filter: Vertical Reels <= 90s
            qs = qs.filter(format=Clip.FormatChoices.REEL, duration_seconds__lte=90)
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
        duration_seconds=min(payload.duration_seconds, 90),
        lecture_source_url=payload.lecture_url,
        filter_key=filter_key,
        category_label=payload.topics[0] if payload.topics else "Tadabbur",
        topic_tags=payload.topics,
        scholar_name=payload.scholar_name,
        quran_reference=payload.quran_reference,
        audio_track=payload.audio_track,
        location_name=payload.location_name,
        allow_tadabbur=payload.allow_tadabbur,
        share_global_explore=payload.share_global_explore,
        ai_audio_transcription=payload.ai_audio_transcription,
        verification_status=Clip.VerificationStatus.PENDING,
    )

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
):
    """
    Returns curated 'Popular this week' clips, 3-column 'Explore Clips' short reels grid,
    and Morning Adhkar audio from the database with real-time search, topic filtering, and sort orders.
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

    base_approved = Clip.objects.filter(
        verification_status=Clip.VerificationStatus.APPROVED
    )

    # 1. Popular This Week query
    popular_qs = _apply_library_filters_and_sort(
        base_approved.filter(is_popular_this_week=True),
        q=q,
        filter_key=topic,
        sort_by=sort_by if sort_by != "recent" else "popular",
    )

    # 2. Explore Short Clips query
    explore_qs = _apply_library_filters_and_sort(
        base_approved,
        q=q,
        filter_key=topic,
        sort_by=sort_by,
    )

    popular_items = [
        LibraryPopularClipSchema(
            id=str(c.id),
            filter_key=c.filter_key,
            category=c.category_label or "Spiritual Growth",
            title=c.title or c.caption[:60],
            speaker=c.scholar_name,
            speaker_slug=_slugify_speaker(c.scholar_name),
            duration=_format_duration_mmss(c.duration_seconds),
            duration_seconds=c.duration_seconds,
            views=_format_compact_views(c.views_count),
            views_count=c.views_count,
            saves_count=c.saves_count,
            image_url=c.poster_url,
            video_url=c.video_url or "/videos/feed1.mp4",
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
            speaker=c.scholar_name,
            speaker_slug=_slugify_speaker(c.scholar_name),
            duration=_format_duration_mmss(c.duration_seconds),
            duration_seconds=c.duration_seconds,
            views=_format_compact_views(c.views_count),
            views_count=c.views_count,
            saves_count=c.saves_count,
            alt=f"{c.title} by {c.scholar_name}",
            image_url=c.poster_url,
            video_url=c.video_url or "/videos/feed1.mp4",
            is_saved=str(c.id) in saved_clip_ids,
            created_at_iso=c.created_at.isoformat(),
        )
        for c in explore_qs
    ]

    return LibraryResponseSchema(
        query=q,
        active_filter=topic,
        sort_by=sort_by,
        total_popular_count=len(popular_items),
        total_explore_count=len(explore_items),
        curated_and_verified=True,
        popular_clips=popular_items,
        explore_clips=explore_items,
        adhkar_audio_drawer=AdhkarAudioDrawerSchema(
            title="Morning Remembrance (Adhkar)",
            reciter="Mishary Alafasy",
            duration="8 mins",
            audio_url="/videos/feed1.mp4",
        ),
    )


@library_router.post("/clips/{clip_id}/bookmark")
@rate_limit("library_bookmark", limit=40, window_seconds=60)
def toggle_library_clip_bookmark(request, clip_id: str):
    """
    Protected Endpoint: Toggles saving/bookmarking a clip in the Library for the authenticated user.
    Guests receive a 401 AUTH_REQUIRED structured error so the frontend redirects to Log In.
    """
    user = require_authenticated_user(request)

    clip = Clip.objects.filter(id=clip_id).first()
    if not clip:
        raise StructuredAPIError(
            status_code=404,
            code="CLIP_NOT_FOUND",
            message="Could not find the requested clip.",
        )

    existing = SavedClip.objects.filter(user=user, clip=clip).first()
    if existing:
        existing.delete()
        Clip.objects.filter(id=clip.id, saves_count__gt=0).update(
            saves_count=F("saves_count") - 1
        )
        is_saved = False
    else:
        SavedClip.objects.create(user=user, clip=clip)
        Clip.objects.filter(id=clip.id).update(saves_count=F("saves_count") + 1)
        is_saved = True

    clip.refresh_from_db(fields=["saves_count"])
    return {
        "status": "ok",
        "clip_id": str(clip.id),
        "is_saved": is_saved,
        "saves_count": clip.saves_count,
    }
