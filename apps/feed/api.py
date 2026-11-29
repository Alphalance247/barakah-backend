"""
Database-Backed API endpoints for the Finite Daily Home Feed (/api/v1/feed/)
and HTTP 206 Partial Content Video Streaming (/api/v1/feed/stream/{filename}).

Implements:
1. Real `MEDIA_ROOT/videos/` byte-range video streaming (`206 Partial Content`, `Accept-Ranges: bytes`,
   `Cache-Control`) so scrubbing/seeking works natively from the Django backend without `frontend/public/videos/`.
2. Real `DailyWatchSession` Fajr-to-Fajr cycle calculation (`05:12 AM` Fajr boundary), excluding already-watched
   clips, enforcing `effective_limit = daily_watch_limit + extra_quota_granted`, and persisting `POST /feed/watched/{clip_id}`
   and `POST /feed/extend`.
3. Real `Following` tab filtering (`tab="following"`) matching `CreatorFollow` relationships.
4. Zero fabricated fallbacks: empty `arabic_ayah` / `ayah_ref` / `avatar` / `0` `comments_count` stay truthful.
"""
from datetime import datetime, time, timedelta
import mimetypes
import os
import re
from pathlib import Path
from typing import Iterator, Literal

from django.conf import settings
from django.db.models import F, Q
from django.http import FileResponse, Http404, HttpRequest, StreamingHttpResponse
from django.utils import timezone
from ninja import Router

from apps.accounts.api import StructuredAPIError
from apps.accounts.auth import get_optional_user, require_authenticated_user
from apps.accounts.models import CreatorFollow
from apps.common.cdn import resolve_cdn_poster_url, resolve_cdn_video_url
from apps.common.ratelimit import rate_limit
from apps.content.models import Clip
from apps.interactions.models import ClipLike, SavedClip
from .models import DailyWatchSession
from .schemas import FiniteFeedResponse, FeedClipSchema

feed_router = Router()

FAJR_RESET_HOUR = 5
FAJR_RESET_MINUTE = 12

SCHOLAR_AVATAR_MAP = {
    "sh. omar sulaiman": "https://lh3.googleusercontent.com/aida-public/AB6AXuDTjBYUNCtw6WFjawNCFE3YA3Vc-TqmysjuMM4ewsZVd_5ERBfPb4_8KGyeo4X_oeGpuIUGfjkJeqdNy6y5txGanG6eTcLYmK3EUzGEo_pWOuw9-sEJeUDzs1hC6JxA6g171cBYo8YCU88GkA41M4LkkeF3xVXGCwBW6q6eHQqogo8qtKy9fXVW0pkWkZ2BRprBgQungDCiaIgpP4VLOYdsGmC3V9GcmUV5dKDNmGI",
    "sh. omar suleiman": "https://lh3.googleusercontent.com/aida-public/AB6AXuDTjBYUNCtw6WFjawNCFE3YA3Vc-TqmysjuMM4ewsZVd_5ERBfPb4_8KGyeo4X_oeGpuIUGfjkJeqdNy6y5txGanG6eTcLYmK3EUzGEo_pWOuw9-sEJeUDzs1hC6JxA6g171cBYo8YCU88GkA41M4LkkeF3xVXGCwBW6q6eHQqogo8qtKy9fXVW0pkWkZ2BRprBgQungDCiaIgpP4VLOYdsGmC3V9GcmUV5dKDNmGI",
    "dr. omar farooq": "https://lh3.googleusercontent.com/aida-public/AB6AXuDQJjRkz_bGa6CkvIUG9qyKhajX0bv0rjmA8KWgedodUDI85TBlXVzTqeO0hfZ6aP5WCfujmuZEsMKBx3ScuENphqEfScl3CuUDFzBZjSCwBXFSWNPdvoGdPC3MVmIjbytZwevzbJ0G-iawZQzhR4qNpfYKcCJZa6DToXf86pJTYgsbEUOsfoDa-rsJlTAH1EYxTlRhjncyIEjbdlIhI_4l-m7viwha76CcKCNKBag",
    "ustadh bilal ismail": "https://lh3.googleusercontent.com/aida-public/AB6AXuCPYoKOKjG5dXlYYIr9sS6TQKSgFzdvaVx6MFKwKvD7g86Eo_ruS3W6OkcmEQYDqRWXJHMq3k9SjuB2YacENIJD6ugSRn0vNexCipfHHexs6JbyCYoSU0s3qcbZvxkEL9edtG9qy3KDbQf3yJAwOL9FhqcQl8ppQIXKJVNFmMbhw8Ckv7JjT2v_FGiCHsYD5bPfZql03b6AvOvl1bkV0trJgljdBohVT4cq3WH7kCs",
    "dr. haifaa younis": "https://lh3.googleusercontent.com/aida-public/AB6AXuAUVZ1yV-YnUDCIkcV4hGZuqN4kcpf6vfBFWYsju7DaMS7tPi6-un16tmITRwelSCSNpwoS3yGfHv-vLFlmlPFmGRINvdiETfK7WYuECLzlajpNBpederD_gxOYC-UDwZc1oHyB5xUnmO2GWTjSsKOnY-rStSF8o27PtwKRSMXp0vLZu4AP0UwgUt72G_rbiUateQi6JqFQX5AYoQ8J8K_TKUnWGBp49_YSWAu4sDc",
    "mufti menk": "https://lh3.googleusercontent.com/aida-public/AB6AXuDM8mtQAYO72OlO8kU-3oZuJgE78x53HMcm9eXfDd1bn221F3WFRdoUn2H2aX6-MKTgRit_zIO6Upet7AW-sSdlzIC6sbUansBguqEoG2Ogc_Ij57m62NmeWeGVKD4Si7Ja7nAPQX94vywpkK3wDKDnoZVl1Z-wt5-zQFocVnByQ6SgZGyFo_9gkEJjYMU4FWtU_3VQCcmt0HGQ-LhsYqHDwDsZPRfrrjc3VQQZmos",
    "ustadh nouman ali khan": "https://lh3.googleusercontent.com/aida-public/AB6AXuDTjBYUNCtw6WFjawNCFE3YA3Vc-TqmysjuMM4ewsZVd_5ERBfPb4_8KGyeo4X_oeGpuIUGfjkJeqdNy6y5txGanG6eTcLYmK3EUzGEo_pWOuw9-sEJeUDzs1hC6JxA6g171cBYo8YCU88GkA41M4LkkeF3xVXGCwBW6q6eHQqogo8qtKy9fXVW0pkWkZ2BRprBgQungDCiaIgpP4VLOYdsGmC3V9GcmUV5dKDNmGI",
}

RANGE_HEADER_RE = re.compile(r"bytes=(\d*)-(\d*)")


def slugify_scholar_name(name: str) -> str:
    """Canonical scholar slugifier shared across feed, library, and follow endpoints."""
    lower = (name or "").strip().lower()
    if "omar farooq" in lower:
        return "dr-omar-farooq"
    if "omar sulaiman" in lower or "omar suleiman" in lower:
        return "sh-omar-sulaiman"
    if "bilal" in lower:
        return "ustadh-bilal-ismail"
    if "haifaa" in lower:
        return "dr-haifaa-younis"
    if "menk" in lower:
        return "mufti-menk"
    if "nouman" in lower:
        return "ustadh-nouman-ali-khan"
    return re.sub(r"[^a-z0-9]+", "-", lower).strip("-") or "scholar"


def compute_current_fajr_cycle() -> tuple[datetime.date, str]:
    """
    Computes the active Fajr-to-Fajr cycle date (rolling over at 05:12 AM local server time)
    and returns `(fajr_cycle_date, human_readable_next_reset_label)`.
    """
    now_local = timezone.localtime(timezone.now())
    today_fajr = now_local.replace(
        hour=FAJR_RESET_HOUR,
        minute=FAJR_RESET_MINUTE,
        second=0,
        microsecond=0,
    )
    if now_local < today_fajr:
        cycle_date = (now_local - timedelta(days=1)).date()
        next_fajr = today_fajr
    else:
        cycle_date = now_local.date()
        next_fajr = today_fajr + timedelta(days=1)

    delta = next_fajr - now_local
    hours_left = int(delta.total_seconds() // 3600)
    mins_left = int((delta.total_seconds() % 3600) // 60)
    reset_label = f"Resets at Fajr (05:12 AM • in {hours_left}h {mins_left}m)"
    return cycle_date, reset_label


def get_or_create_fajr_watch_session(user) -> DailyWatchSession:
    """Gets or creates the user's `DailyWatchSession` for the current Fajr cycle."""
    cycle_date, _ = compute_current_fajr_cycle()
    session_obj, _ = DailyWatchSession.objects.get_or_create(
        user=user,
        fajr_cycle_date=cycle_date,
        defaults={
            "watched_clip_ids": [],
            "watched_count": 0,
            "extra_quota_granted": 0,
        },
    )
    return session_obj


def _file_chunk_iterator(
    file_path: Path,
    offset: int,
    length: int,
    chunk_size: int = 65536,
) -> Iterator[bytes]:
    with open(file_path, "rb") as f:
        f.seek(offset)
        remaining = length
        while remaining > 0:
            read_size = min(chunk_size, remaining)
            data = f.read(read_size)
            if not data:
                break
            remaining -= len(data)
            yield data


@feed_router.get("/stream/{filename}")
def stream_video_byte_range(request: HttpRequest, filename: str):
    """
    Serves vertical Reel MP4/WebM files directly from `MEDIA_ROOT/videos/` with full
    RFC 7233 HTTP 206 Partial Content (`Accept-Ranges: bytes`) and CDN `Cache-Control` headers
    so HTML5 `<video>` seeking, scrubbing, and progressive buffering work seamlessly.
    """
    safe_name = os.path.basename(filename)
    if safe_name != filename or ".." in safe_name:
        raise Http404("Invalid media filename.")

    media_videos_dir = Path(settings.MEDIA_ROOT) / "videos"
    file_path = media_videos_dir / safe_name
    if not file_path.is_file():
        raise Http404("Requested video file was not found in backend media storage.")

    file_size = file_path.stat().st_size
    content_type, _ = mimetypes.guess_type(str(file_path))
    content_type = content_type or "video/mp4"
    cache_max_age = getattr(settings, "BARAKAH_MEDIA_CACHE_MAX_AGE", 604800)

    range_header = request.headers.get("Range", "").strip()
    range_match = RANGE_HEADER_RE.match(range_header) if range_header else None

    if range_match:
        start_str, end_str = range_match.groups()
        start = int(start_str) if start_str else 0
        end = int(end_str) if end_str else file_size - 1
        end = min(end, file_size - 1)

        if start >= file_size or start > end:
            err_resp = StreamingHttpResponse(status=416)
            err_resp["Content-Range"] = f"bytes */{file_size}"
            return err_resp

        chunk_length = (end - start) + 1
        response = StreamingHttpResponse(
            _file_chunk_iterator(file_path, start, chunk_length),
            status=206,
            content_type=content_type,
        )
        response["Content-Length"] = str(chunk_length)
        response["Content-Range"] = f"bytes {start}-{end}/{file_size}"
    else:
        response = FileResponse(
            open(file_path, "rb"),
            status=200,
            content_type=content_type,
        )
        response["Content-Length"] = str(file_size)

    response["Accept-Ranges"] = "bytes"
    response["Cache-Control"] = f"public, max-age={cache_max_age}"
    return response


@feed_router.get("", response=FiniteFeedResponse)
@feed_router.get("/", response=FiniteFeedResponse)
@rate_limit("feed_read", limit=120, window_seconds=60)
def get_home_feed(
    request: HttpRequest,
    tab: Literal["explore", "following"] = "explore",
    guest_extra_quota: int = 0,
    guest_watched_count: int = 0,
    focus_clip_id: str = "",
):
    """
    Returns the finite daily Reels feed from `Clip` rows stored in the database.
    - Reads/writes the authenticated user's real `DailyWatchSession` for the current Fajr cycle,
      prioritizing unwatched clips and capping returned clips to `remaining_today = effective_limit - watched_today`.
    - If a user increases their `daily_watch_limit` (e.g. 20 -> 30 or 50) or extends (+10), `remaining_today`
      becomes > 0 and clips are unlocked immediately (cycling catalog items if unwatched items are fewer than `remaining_today`).
    - Supports `focus_clip_id` so tapping a clip from `/saved`, `/library`, or `/profile` plays that exact clip first.
    """
    cycle_date, reset_label = compute_current_fajr_cycle()
    max_cap = getattr(settings, "BARAKAH_MAX_CLIP_DURATION_SECONDS", 120)
    cdn_configured = bool(getattr(settings, "BARAKAH_CDN_BASE_URL", ""))

    if tab == "following":
        user = require_authenticated_user(request)
    else:
        user = get_optional_user(request)

    liked_clip_ids: set[str] = set()
    saved_clip_ids: set[str] = set()
    followed_creator_ids: set = set()
    followed_slugs: set[str] = set()
    followed_names: list[str] = []
    watched_clip_ids: list[str] = []

    if user:
        watch_session = get_or_create_fajr_watch_session(user)
        daily_limit = int(user.daily_watch_limit)
        extra_quota = int(watch_session.extra_quota_granted)
        effective_limit = watch_session.effective_limit
        watched_clip_ids = [str(cid) for cid in (watch_session.watched_clip_ids or [])]
        watched_today = int(watch_session.watched_count)

        liked_clip_ids = {
            str(cid)
            for cid in ClipLike.objects.filter(user=user).values_list(
                "clip_id", flat=True
            )
        }
        saved_clip_ids = {
            str(cid)
            for cid in SavedClip.objects.filter(user=user).values_list(
                "clip_id", flat=True
            )
        }
        follows = list(
            CreatorFollow.objects.filter(follower=user).select_related("creator")
        )
        for rel in follows:
            followed_creator_ids.add(rel.creator_id)
            followed_slugs.add(rel.creator.username.lower())
            if rel.creator.full_name:
                followed_names.append(rel.creator.full_name)
    else:
        daily_limit = getattr(settings, "BARAKAH_DEFAULT_DAILY_WATCH_LIMIT", 20)
        extra_quota = max(0, min(int(guest_extra_quota), 200))
        effective_limit = daily_limit + extra_quota
        watched_today = max(0, int(guest_watched_count))

    remaining = max(0, effective_limit - watched_today)
    clean_focus_id = focus_clip_id.strip()

    # If a user specifically tapped a clip from Saved/Library (`focus_clip_id`), allow playing it even if caught up;
    # otherwise enforce the finite daily quota strictly when `remaining == 0`.
    if remaining == 0 and not clean_focus_id:
        return FiniteFeedResponse(
            tab=tab,
            daily_limit=daily_limit,
            extra_quota_granted=extra_quota,
            effective_limit=effective_limit,
            watched_today=watched_today,
            remaining_today=0,
            is_caught_up=True,
            fajr_cycle_date=cycle_date.isoformat(),
            cdn_enabled=cdn_configured,
            max_clip_duration_seconds=max_cap,
            reset_time_label=reset_label,
            clips=[],
        )

    # Base queryset: only APPROVED vertical Reels that actually have a stored video_url
    base_qs = (
        Clip.objects.filter(
            verification_status=Clip.VerificationStatus.APPROVED,
            format=Clip.FormatChoices.REEL,
        )
        .exclude(video_url="")
        .select_related("creator")
    )

    # Real `Following` tab filter: only clips uploaded by creators the user actually follows
    if tab == "following":
        if not followed_creator_ids:
            return FiniteFeedResponse(
                tab=tab,
                daily_limit=daily_limit,
                extra_quota_granted=extra_quota,
                effective_limit=effective_limit,
                watched_today=watched_today,
                remaining_today=remaining,
                is_caught_up=False,
                fajr_cycle_date=cycle_date.isoformat(),
                cdn_enabled=cdn_configured,
                max_clip_duration_seconds=max_cap,
                reset_time_label=reset_label,
                clips=[],
            )
        base_qs = base_qs.filter(creator_id__in=followed_creator_ids)

    target_slots = max(1, remaining) if clean_focus_id else remaining

    # 1. Prioritize unwatched clips first
    unwatched_qs = base_qs.exclude(id__in=watched_clip_ids) if watched_clip_ids else base_qs
    selected_clips: list[Clip] = list(unwatched_qs.order_by("-created_at")[:target_slots])

    # 2. If the user raised their daily limit (e.g. 20 -> 30 or 50) or tapped '+10 clips' and our DB catalog
    #    has fewer unwatched clips than `target_slots`, fill remaining slots from `base_qs` WITHOUT ever
    #    duplicating a clip ID inside the same response. (On `following`, only recycle if zero unwatched remain.)
    should_recycle_catalog = (
        len(selected_clips) < target_slots
        and (tab == "explore" or len(selected_clips) == 0)
    )
    if should_recycle_catalog:
        already_picked_ids = {c.id for c in selected_clips}
        all_catalog = list(base_qs.order_by("created_at"))
        if all_catalog:
            # Rotate starting offset by `watched_today` so successive '+10 clips' extensions
            # serve fresh slices of the catalog (e.g. 0..9 first, then 10..19 next)
            offset = watched_today % len(all_catalog)
            rotated_catalog = all_catalog[offset:] + all_catalog[:offset]
            for candidate in rotated_catalog:
                if len(selected_clips) >= target_slots:
                    break
                if candidate.id not in already_picked_ids:
                    selected_clips.append(candidate)
                    already_picked_ids.add(candidate.id)

    # 3. If `focus_clip_id` was passed (e.g. from /saved or /library), place that exact clip at index 0
    if clean_focus_id:
        focused = Clip.objects.filter(id=clean_focus_id).select_related("creator").first()
        if focused and focused.video_url:
            selected_clips = [focused] + [c for c in selected_clips if str(c.id) != str(focused.id)]
            selected_clips = selected_clips[:target_slots]

    # Final strict uniqueness guard so `clips` never contains duplicate UUIDs
    seen_clip_ids: set[str] = set()
    approved_clips: list[Clip] = []
    for clip_item in selected_clips:
        cid_str = str(clip_item.id)
        if cid_str not in seen_clip_ids:
            seen_clip_ids.add(cid_str)
            approved_clips.append(clip_item)

    serialized_clips: list[FeedClipSchema] = []
    for clip in approved_clips:
        resolved_video = resolve_cdn_video_url(clip.video_url, request=request)
        if not resolved_video:
            continue

        cid = str(clip.id)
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
                reshares_count=clip.reshares_count,
                is_liked=cid in liked_clip_ids,
                is_saved=cid in saved_clip_ids,
                is_following=is_creator_followed,
                duration_seconds=min(clip.duration_seconds, max_cap),
                max_duration_seconds=max_cap,
            )
        )

    return FiniteFeedResponse(
        tab=tab,
        daily_limit=daily_limit,
        extra_quota_granted=extra_quota,
        effective_limit=effective_limit,
        watched_today=watched_today,
        remaining_today=remaining,
        is_caught_up=(remaining == 0 and not clean_focus_id),
        fajr_cycle_date=cycle_date.isoformat(),
        cdn_enabled=cdn_configured,
        max_clip_duration_seconds=max_cap,
        reset_time_label=reset_label,
        clips=serialized_clips,
    )


@feed_router.post("/watched/{clip_id}")
@rate_limit("feed_mark_watched", limit=120, window_seconds=60)
def mark_clip_watched(request: HttpRequest, clip_id: str):
    """
    Records that a clip was watched during today's Fajr cycle:
    - Increments `Clip.views_count` in the database.
    - Appends `clip_id` to `DailyWatchSession.watched_clip_ids` and increments `watched_count`
      so both unique watches and unlocked extra-quota views advance smoothly up to `effective_limit`.
    """
    clip = Clip.objects.filter(id=clip_id).first()
    if not clip:
        raise StructuredAPIError(
            status_code=404,
            code="CLIP_NOT_FOUND",
            message="Clip not found.",
        )

    Clip.objects.filter(id=clip.id).update(views_count=F("views_count") + 1)

    user = get_optional_user(request)
    if not user:
        return {
            "status": "ok",
            "authenticated": False,
            "clip_id": str(clip.id),
        }

    session_obj = get_or_create_fajr_watch_session(user)
    watched_ids = [str(cid) for cid in (session_obj.watched_clip_ids or [])]
    cid_str = str(clip.id)
    if cid_str not in watched_ids:
        watched_ids.append(cid_str)
    session_obj.watched_clip_ids = watched_ids
    session_obj.watched_count = int(session_obj.watched_count) + 1
    session_obj.save(update_fields=["watched_clip_ids", "watched_count", "updated_at"])

    remaining = max(0, session_obj.effective_limit - session_obj.watched_count)
    return {
        "status": "ok",
        "authenticated": True,
        "clip_id": cid_str,
        "watched_today": session_obj.watched_count,
        "effective_limit": session_obj.effective_limit,
        "remaining_today": remaining,
        "is_caught_up": session_obj.is_caught_up,
    }


@feed_router.post("/extend")
@rate_limit("feed_extend", limit=20, window_seconds=60)
def extend_daily_watch_session(request: HttpRequest, extra_clips: int = 10):
    """
    Persists `+10` intentional clips onto today's `DailyWatchSession.extra_quota_granted`
    when a user taps 'Watch 10 more clips today' on the All Caught Up screen.
    Always unlocks `safe_extra` clips above `max(effective_limit, watched_count)` so the user
    immediately gets 10 playable clips even if they previously lowered their daily limit.
    """
    safe_extra = max(1, min(int(extra_clips), 30))
    user = get_optional_user(request)
    if not user:
        return {
            "status": "extended",
            "authenticated": False,
            "extra_clips_added": safe_extra,
        }

    session_obj = get_or_create_fajr_watch_session(user)
    base_ceiling = max(int(session_obj.effective_limit), int(session_obj.watched_count))
    target_effective = base_ceiling + safe_extra
    session_obj.extra_quota_granted = max(
        0, target_effective - int(user.daily_watch_limit)
    )
    session_obj.save(update_fields=["extra_quota_granted", "updated_at"])

    remaining = max(0, session_obj.effective_limit - session_obj.watched_count)
    return {
        "status": "extended",
        "authenticated": True,
        "user": user.username,
        "extra_clips_added": safe_extra,
        "extra_quota_granted": session_obj.extra_quota_granted,
        "effective_limit": session_obj.effective_limit,
        "watched_today": session_obj.watched_count,
        "remaining_today": remaining,
        "is_caught_up": session_obj.is_caught_up,
    }
