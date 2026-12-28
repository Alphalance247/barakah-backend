"""
Database-Backed API endpoints for the Paginated Finite Daily Home Feed (/api/v1/feed/)
and HTTP 206 Partial Content Video Streaming (/api/v1/feed/stream/{filename}).

Implements:
1. Real `MEDIA_ROOT/videos/` byte-range video streaming (`206 Partial Content`, `Accept-Ranges: bytes`,
   `Cache-Control`) so scrubbing/seeking works natively from the Django backend.
2. Persisted Daily Deck (`DailyWatchSession.session_deck_ids` + `watched_slot_indices`) resetting at Fajr (`05:12 AM`):
   - Locks in today's ordered deck of `effective_limit` slots (e.g. 20, 30, or 50, growing when extended by +10).
   - Paginates in 10-clip batches (`limit=10`, `cursor` -> `next_cursor`, `has_more`) for fast infinite scrolling.
   - Tracks completion by `slot_index` so scrolling back to re-watch an earlier clip NEVER double-counts.
   - Preserves earlier clips in the deck and returns `resume_slot_index` so navigating away and returning
     resumes right where the user left off without shrinking or wiping out earlier clips.
"""
from datetime import datetime, time, timedelta
import mimetypes
import os
import random
import re
from pathlib import Path
from typing import Iterator, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.http import FileResponse, Http404, HttpRequest, StreamingHttpResponse
from django.utils import timezone
from ninja import Router

from apps.accounts.api import StructuredAPIError
from apps.accounts.auth import get_optional_user, require_authenticated_user
from apps.accounts.models import CreatorFollow
from apps.common.cdn import (
    resolve_cdn_hls_url,
    resolve_cdn_poster_url,
    resolve_cdn_video_url,
    resolve_clip_media_payload,
)
from apps.common.ratelimit import rate_limit
from apps.common.validators import clean_avatar_url, parse_uuid_or_none
from apps.content.models import Clip
from apps.interactions.models import ClipLike, ClipReshare, SavedClip
from .models import DailyWatchSession
from .ranking import rank_feed_candidates
from .schemas import FiniteFeedResponse, FeedClipSchema

feed_router = Router()

FAJR_RESET_HOUR = 5
FAJR_RESET_MINUTE = 12
DEFAULT_PAGE_SIZE = 10
MAX_DAILY_EXTRA_QUOTA = 20

RANGE_HEADER_RE = re.compile(r"bytes=(\d*)-(\d*)")


def slugify_scholar_name(name: str) -> str:
    """Canonical URL-safe slugifier shared across feed, library, and creator endpoints."""
    lower = (name or "").strip().lower()
    return re.sub(r"[^a-z0-9]+", "-", lower).strip("-") or "creator"


def compute_current_fajr_cycle(tz_name: str | None = None) -> tuple[datetime.date, str]:
    """
    Computes the active Fajr-to-Fajr cycle date in the caller's local IANA timezone
    (falling back to server local/UTC only if `tz_name` is missing or invalid).
    """
    tzinfo = None
    clean_tz = (tz_name or "").strip()
    if clean_tz:
        try:
            tzinfo = ZoneInfo(clean_tz)
        except ZoneInfoNotFoundError:
            tzinfo = None

    now_local = timezone.localtime(timezone.now(), timezone=tzinfo)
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
    reset_label = f"Resets daily at Fajr • in {hours_left}h {mins_left}m"
    return cycle_date, reset_label


def get_or_create_fajr_watch_session(
    user,
    tz_name: str | None = None,
    *,
    for_update: bool = False,
) -> DailyWatchSession:
    """
    Gets or creates the user's `DailyWatchSession` for the current Fajr cycle.
    When `for_update=True` (must be called inside `transaction.atomic()`), locks the row
    with `select_for_update()` so concurrent watch/extend/refresh requests never lose slots.
    """
    cycle_date, _ = compute_current_fajr_cycle(tz_name)
    defaults = {
        "session_deck_ids": [],
        "watched_slot_indices": [],
        "watched_clip_ids": [],
        "watched_count": 0,
        "extra_quota_granted": 0,
    }
    qs = DailyWatchSession.objects.select_for_update() if for_update else DailyWatchSession.objects
    session_obj = qs.filter(user=user, fajr_cycle_date=cycle_date).first()
    if session_obj is not None:
        return session_obj
    try:
        with transaction.atomic():
            return DailyWatchSession.objects.create(
                user=user,
                fajr_cycle_date=cycle_date,
                **defaults,
            )
    except IntegrityError:
        return qs.get(user=user, fajr_cycle_date=cycle_date)


def _parse_watched_slots(raw_slots) -> set[int]:
    parsed: set[int] = set()
    if not isinstance(raw_slots, list):
        return parsed
    for val in raw_slots:
        try:
            idx = int(val)
            if idx >= 0:
                parsed.add(idx)
        except (TypeError, ValueError):
            continue
    return parsed


def _build_deck_ids(
    existing_deck: list[str],
    catalog_ids: list[str],
    target_length: int,
) -> list[str]:
    """
    Preserves existing ordered unique `existing_deck` slots and fills up to
    `min(target_length, len(unique catalog_ids))` without repeating the same clip.
    """
    if not catalog_ids or target_length <= 0:
        return []

    valid_set = set(catalog_ids)
    deck: list[str] = []
    used_set: set[str] = set()
    for cid in existing_deck:
        if cid in valid_set and cid not in used_set:
            deck.append(cid)
            used_set.add(cid)
            if len(deck) >= target_length:
                return deck

    for cid in catalog_ids:
        if len(deck) >= target_length:
            break
        if cid not in used_set:
            deck.append(cid)
            used_set.add(cid)

    return deck


def _sync_user_daily_deck(
    session_obj: DailyWatchSession,
    catalog_ids: list[str],
    effective_limit: int,
) -> tuple[list[str], set[int], int]:
    """
    Ensures `session_obj.session_deck_ids` has `max(0, effective_limit - carried_watched_count)`
    ordered clip IDs and `watched_count == carried_watched_count + len(watched_slot_indices)`.
    """
    raw_deck = [str(cid) for cid in (session_obj.session_deck_ids or [])]
    watched_slots = _parse_watched_slots(session_obj.watched_slot_indices)
    legacy_watched_ids = [str(cid) for cid in (session_obj.watched_clip_ids or [])]
    carried = max(0, int(getattr(session_obj, "carried_watched_count", 0) or 0))
    deck_target_length = max(0, effective_limit - carried)
    dirty = False

    if deck_target_length == 0:
        if raw_deck or watched_slots:
            raw_deck = []
            watched_slots = set()
            dirty = True
    elif not raw_deck and catalog_ids:
        # Seamless migration for sessions started before `session_deck_ids` existed
        seed_prefix = (
            [cid for cid in legacy_watched_ids if cid in set(catalog_ids)]
            if carried == 0
            else []
        )
        raw_deck = _build_deck_ids(seed_prefix, catalog_ids, deck_target_length)
        if carried == 0 and not watched_slots and int(session_obj.watched_count) > 0:
            migrated_count = min(int(session_obj.watched_count), len(raw_deck))
            watched_slots = set(range(migrated_count))
        dirty = True
    else:
        next_deck = _build_deck_ids(raw_deck, catalog_ids, deck_target_length)
        if next_deck != raw_deck:
            raw_deck = next_deck
            dirty = True

    clamped_slots = {s for s in watched_slots if s < len(raw_deck)}
    if clamped_slots != watched_slots:
        watched_slots = clamped_slots
        dirty = True

    exact_watched_count = carried + len(watched_slots)
    if int(session_obj.watched_count) != exact_watched_count:
        session_obj.watched_count = exact_watched_count
        dirty = True

    if dirty:
        session_obj.session_deck_ids = raw_deck
        session_obj.watched_slot_indices = sorted(watched_slots)
        session_obj.watched_count = exact_watched_count
        session_obj.save(
            update_fields=[
                "session_deck_ids",
                "watched_slot_indices",
                "watched_count",
                "updated_at",
            ]
        )

    return raw_deck, watched_slots, carried


CANDIDATE_RANKING_FIELDS = (
    "id",
    "creator_id",
    "creator__country_code",
    "filter_key",
    "category_label",
    "topic_tags",
    "location_name",
    "title",
    "caption",
    "likes_count",
    "saves_count",
    "comments_count",
    "reshares_count",
    "views_count",
    "created_at",
)


def _get_ranked_catalog_ids(
    base_qs,
    *,
    user,
    cycle_date,
    effective_limit: int,
    seed_override: int | str | None = None,
    tz_name: str = "",
    avoid_first_id: str = "",
) -> list[str]:
    """
    Fetches lightweight candidate metadata (never full ORM models) and runs the
    multi-signal personalized ranking + per-user stochastic exploration engine.
    """
    pool_limit = min(max(effective_limit * 5, 200), 300)
    candidates = list(base_qs.values(*CANDIDATE_RANKING_FIELDS)[:pool_limit])
    return rank_feed_candidates(
        candidates,
        user=user,
        cycle_date=cycle_date,
        seed_override=seed_override,
        tz_name=tz_name,
        avoid_first_id=avoid_first_id,
    )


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

    # Approval gate: only stream files belonging to an APPROVED clip (or to the clip's own uploader / staff)
    matching_clips = Clip.objects.filter(video_url__endswith=safe_name)
    has_approved = matching_clips.filter(
        verification_status=Clip.VerificationStatus.APPROVED
    ).exists()
    if not has_approved:
        requester = get_optional_user(request)
        can_preview_unapproved = bool(
            requester
            and (
                requester.is_staff
                or requester.is_superuser
                or matching_clips.filter(creator=requester).exists()
            )
        )
        if not can_preview_unapproved:
            raise Http404("Requested video is not publicly available.")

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
    cursor: int | None = None,
    limit: int = DEFAULT_PAGE_SIZE,
    focus_clip_id: str = "",
    refresh_seed: int | None = None,
    session_seed: str = "",
    tz: str = "",
):
    """
    Returns a paginated 10-item slice (`limit=10`, `cursor` -> `next_cursor`, `has_more`)
    of today's persisted finite Daily Deck (`DailyWatchSession.session_deck_ids`).
    - Hydrates ONLY the clips needed for the current page (never loads the entire catalog).
    - Enforces finite limits across both `explore` and `following` tabs and caps guests server-side.
    - Respects the caller's IANA timezone (`tz`) for Fajr reset boundaries.
    """
    cycle_date, reset_label = compute_current_fajr_cycle(tz)
    max_cap = getattr(settings, "BARAKAH_MAX_CLIP_DURATION_SECONDS", 180)
    cdn_configured = bool(getattr(settings, "BARAKAH_CDN_BASE_URL", ""))
    safe_limit = max(1, min(int(limit), 20))
    clean_focus_id = focus_clip_id.strip()

    if tab == "following":
        user = require_authenticated_user(request)
    else:
        user = get_optional_user(request)
        if user and not user.is_email_verified:
            user = None

    liked_clip_ids: set[str] = set()
    saved_clip_ids: set[str] = set()
    reshared_clip_ids: set[str] = set()
    followed_creator_ids: set = set()

    if user:
        watch_session = get_or_create_fajr_watch_session(user, tz_name=tz)
        daily_limit = int(user.daily_watch_limit)
        extra_quota = min(int(watch_session.extra_quota_granted), MAX_DAILY_EXTRA_QUOTA)
        effective_limit = daily_limit + extra_quota
        can_extend_today = extra_quota < MAX_DAILY_EXTRA_QUOTA

        # NOTE: like / save / reshare sets are intentionally NOT loaded here.
        # They are only needed to decorate the clips on the page actually being
        # served, so they are fetched further down scoped to `page_ids`. Loading
        # them per-user made request cost grow with a user's lifetime history.
        if tab == "following":
            # Only the Following tab needs this up front: it filters the catalog.
            followed_creator_ids = set(
                CreatorFollow.objects.filter(follower=user).values_list(
                    "creator_id", flat=True
                )
            )
    else:
        watch_session = None
        daily_limit = getattr(settings, "BARAKAH_DEFAULT_DAILY_WATCH_LIMIT", 30)
        # Guests cannot invent arbitrary quotas from client query params
        extra_quota = 0
        effective_limit = daily_limit
        can_extend_today = False

    base_approved_qs = (
        Clip.objects.filter(
            verification_status=Clip.VerificationStatus.APPROVED,
            format__in=[Clip.FormatChoices.REEL, Clip.FormatChoices.POST],
        )
        .filter(~Q(video_url="") | ~Q(poster_url=""))
        .order_by("-created_at")
    )

    if tab == "following":
        watched_today = int(watch_session.watched_count) if watch_session else 0
        remaining = max(0, effective_limit - watched_today)
        if remaining == 0 and not clean_focus_id:
            return FiniteFeedResponse(
                tab=tab,
                daily_limit=daily_limit,
                extra_quota_granted=extra_quota,
                max_daily_extra_quota=MAX_DAILY_EXTRA_QUOTA,
                can_extend_today=can_extend_today,
                effective_limit=effective_limit,
                watched_today=watched_today,
                carried_watched_count=0,
                remaining_today=0,
                total_deck_count=0,
                cursor=0,
                next_cursor=None,
                has_more=False,
                resume_slot_index=0,
                initial_local_index=0,
                is_caught_up=True,
                fajr_cycle_date=cycle_date.isoformat(),
                cdn_enabled=cdn_configured,
                max_clip_duration_seconds=max_cap,
                reset_time_label=reset_label,
                clips=[],
            )
        if not followed_creator_ids:
            return FiniteFeedResponse(
                tab=tab,
                daily_limit=daily_limit,
                extra_quota_granted=extra_quota,
                max_daily_extra_quota=MAX_DAILY_EXTRA_QUOTA,
                can_extend_today=can_extend_today,
                effective_limit=effective_limit,
                watched_today=watched_today,
                carried_watched_count=0,
                remaining_today=remaining,
                total_deck_count=0,
                cursor=0,
                next_cursor=None,
                has_more=False,
                resume_slot_index=0,
                initial_local_index=0,
                is_caught_up=False,
                fajr_cycle_date=cycle_date.isoformat(),
                cdn_enabled=cdn_configured,
                max_clip_duration_seconds=max_cap,
                reset_time_label=reset_label,
                clips=[],
            )
        followed_ids = _get_ranked_catalog_ids(
            base_approved_qs.filter(creator_id__in=followed_creator_ids),
            user=user,
            cycle_date=cycle_date,
            effective_limit=max(effective_limit, 60),
            seed_override=refresh_seed if refresh_seed is not None else (session_seed.strip() or None),
            tz_name=tz,
        )
        deck_ids = followed_ids[:remaining]
        watched_slots: set[int] = set()
        carried_watched = 0
    else:
        effective_seed: int | str | None = (
            refresh_seed
            if refresh_seed is not None
            else (session_seed.strip() or None)
        )
        catalog_ids = _get_ranked_catalog_ids(
            base_approved_qs,
            user=user,
            cycle_date=cycle_date,
            effective_limit=effective_limit,
            seed_override=effective_seed,
            tz_name=tz,
        )

        if watch_session:
            with transaction.atomic():
                locked_session = get_or_create_fajr_watch_session(
                    user, tz_name=tz, for_update=True
                )
                deck_ids, watched_slots, carried_watched = _sync_user_daily_deck(
                    locked_session,
                    catalog_ids=catalog_ids,
                    effective_limit=effective_limit,
                )
                watched_today = carried_watched + len(watched_slots)
        else:
            carried_watched = 0
            deck_ids = _build_deck_ids([], catalog_ids, effective_limit)
            watched_slots = set()
            watched_today = 0

    # Optional deep-link override (`/feed?clip=<id>`) — strictly APPROVED clips (or uploader/staff)
    focus_uuid = parse_uuid_or_none(clean_focus_id) if clean_focus_id else None
    if focus_uuid:
        focused_qs = Clip.objects.filter(id=focus_uuid).filter(
            ~Q(video_url="") | ~Q(poster_url="")
        )
        if not (user and (user.is_staff or user.is_superuser)):
            if user:
                focused_qs = focused_qs.filter(
                    Q(verification_status=Clip.VerificationStatus.APPROVED)
                    | Q(creator=user)
                )
            else:
                focused_qs = focused_qs.filter(
                    verification_status=Clip.VerificationStatus.APPROVED
                )
        focused = focused_qs.only("id").first()
        if focused:
            fid = str(focused.id)
            if not deck_ids or deck_ids[0] != fid:
                deck_ids = [fid] + [cid for cid in deck_ids if cid != fid]
                deck_ids = deck_ids[: max(1, effective_limit)]

    total_deck_count = len(deck_ids)
    remaining = max(0, effective_limit - watched_today)
    resume_slot_index = next(
        (i for i in range(total_deck_count) if i not in watched_slots),
        total_deck_count,
    )

    if (
        not clean_focus_id
        and (remaining == 0 or (total_deck_count > 0 and resume_slot_index >= total_deck_count))
    ):
        return FiniteFeedResponse(
            tab=tab,
            daily_limit=daily_limit,
            extra_quota_granted=extra_quota,
            max_daily_extra_quota=MAX_DAILY_EXTRA_QUOTA,
            can_extend_today=can_extend_today,
            effective_limit=effective_limit,
            watched_today=watched_today,
            carried_watched_count=carried_watched,
            remaining_today=0,
            total_deck_count=total_deck_count,
            cursor=total_deck_count,
            next_cursor=None,
            has_more=False,
            resume_slot_index=total_deck_count,
            initial_local_index=0,
            is_caught_up=True,
            fajr_cycle_date=cycle_date.isoformat(),
            cdn_enabled=cdn_configured,
            max_clip_duration_seconds=max_cap,
            reset_time_label=reset_label,
            clips=[],
        )

    # Determine paginated 10-item window (`start_idx .. end_idx`)
    if cursor is None:
        if clean_focus_id or resume_slot_index < safe_limit:
            start_idx = 0
        else:
            start_idx = min(
                max(0, resume_slot_index - 2),
                max(0, total_deck_count - safe_limit),
            )
    else:
        start_idx = max(0, min(int(cursor), total_deck_count))

    end_idx = min(start_idx + safe_limit, total_deck_count)
    has_more = end_idx < total_deck_count
    next_cursor = end_idx if has_more else None
    initial_local_index = (
        0
        if clean_focus_id
        else max(0, min(resume_slot_index - start_idx, max(0, (end_idx - start_idx) - 1)))
    )

    # Hydrate ONLY the <=10 Clip rows for this page!
    page_ids = list(dict.fromkeys(deck_ids[start_idx:end_idx]))
    page_clips = (
        Clip.objects.filter(id__in=page_ids)
        .select_related("creator")
        .prefetch_related("media_assets")
    )
    clip_lookup = {str(c.id): c for c in page_clips}

    # Hydrate the viewer's interaction flags for THIS PAGE ONLY. Scoped by
    # `clip_id__in`, these ride the (user, clip) unique indexes and stay O(page
    # size) no matter how long the viewer has been using Barakah.
    if user and page_ids:
        liked_clip_ids = {
            str(cid)
            for cid in ClipLike.objects.filter(
                user=user, clip_id__in=page_ids
            ).values_list("clip_id", flat=True)
        }
        saved_clip_ids = {
            str(cid)
            for cid in SavedClip.objects.filter(
                user=user, clip_id__in=page_ids
            ).values_list("clip_id", flat=True)
        }
        reshared_clip_ids = {
            str(cid)
            for cid in ClipReshare.objects.filter(
                user=user, clip_id__in=page_ids
            ).values_list("clip_id", flat=True)
        }
        if tab != "following":
            # Following tab already loaded the full set to build the catalog.
            page_creator_ids = {
                c.creator_id for c in clip_lookup.values() if c.creator_id
            }
            if page_creator_ids:
                followed_creator_ids = set(
                    CreatorFollow.objects.filter(
                        follower=user, creator_id__in=page_creator_ids
                    ).values_list("creator_id", flat=True)
                )

    serialized_clips: list[FeedClipSchema] = []
    for slot_i in range(start_idx, end_idx):
        cid = deck_ids[slot_i]
        clip = clip_lookup.get(cid)
        if not clip:
            continue
        resolved_video = resolve_cdn_video_url(clip.resolved_video_url, request=request)
        media_type, media_urls = resolve_clip_media_payload(clip)
        if media_type == "VIDEO" and not resolved_video:
            continue
        if media_type == "IMAGE" and not media_urls:
            continue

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
        topic_label = (clip.category_label or clip.filter_key or "Tadabbur").split("•")[0].strip()

        serialized_clips.append(
            FeedClipSchema(
                id=cid,
                slot_index=slot_i,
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
                topic_label=topic_label,
                is_own_upload=bool(user and clip.creator_id == user.id),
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
                reshares_count=clip.reshares_count,
                is_liked=cid in liked_clip_ids,
                is_saved=cid in saved_clip_ids,
                is_reshared=cid in reshared_clip_ids,
                is_following=clip.creator_id in followed_creator_ids,
                duration_seconds=min(clip.duration_seconds, max_cap),
                max_duration_seconds=max_cap,
            )
        )

    return FiniteFeedResponse(
        tab=tab,
        daily_limit=daily_limit,
        extra_quota_granted=extra_quota,
        max_daily_extra_quota=MAX_DAILY_EXTRA_QUOTA,
        can_extend_today=can_extend_today,
        effective_limit=effective_limit,
        watched_today=watched_today,
        carried_watched_count=carried_watched,
        remaining_today=remaining,
        total_deck_count=total_deck_count,
        cursor=start_idx,
        next_cursor=next_cursor,
        has_more=has_more,
        resume_slot_index=resume_slot_index,
        initial_local_index=initial_local_index,
        is_caught_up=False,
        fajr_cycle_date=cycle_date.isoformat(),
        cdn_enabled=cdn_configured,
        max_clip_duration_seconds=max_cap,
        reset_time_label=reset_label,
        clips=serialized_clips,
    )


@feed_router.post("/watched/{clip_id}")
@rate_limit("feed_mark_watched", limit=120, window_seconds=60)
def mark_clip_watched(
    request: HttpRequest,
    clip_id: str,
    slot_index: int | None = None,
    tz: str = "",
):
    """
    Marks a specific Daily Deck `slot_index` completed for today's Fajr session inside
    a row-locked database transaction so concurrent requests can never lose watched slots:
    - Returns 404 for malformed or non-approved clip IDs.
    - Never lets unauthenticated callers inflate `views_count`, and deduplicates authenticated views per day.
    """
    clip_uuid = parse_uuid_or_none(clip_id)
    if clip_uuid is None:
        raise StructuredAPIError(
            status_code=404,
            code="CLIP_NOT_FOUND",
            message="Clip not found.",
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

    user = get_optional_user(request)
    if not user or not user.is_email_verified:
        return {
            "status": "ok",
            "authenticated": False,
            "clip_id": str(clip.id),
            "slot_index": slot_index,
        }

    cid_str = str(clip.id)
    cycle_date, _ = compute_current_fajr_cycle(tz)

    with transaction.atomic():
        session_obj = get_or_create_fajr_watch_session(user, tz_name=tz, for_update=True)
        catalog_ids = [
            str(cid)
            for cid in Clip.objects.filter(
                verification_status=Clip.VerificationStatus.APPROVED,
                format__in=[Clip.FormatChoices.REEL, Clip.FormatChoices.POST],
            )
            .filter(~Q(video_url="") | ~Q(poster_url=""))
            .order_by("-created_at")
            .values_list("id", flat=True)[: max(session_obj.effective_limit * 3, 150)]
        ]
        deck_ids, watched_slots, carried = _sync_user_daily_deck(
            session_obj,
            catalog_ids=catalog_ids,
            effective_limit=session_obj.effective_limit,
        )

        target_slot: int | None = None
        if slot_index is not None and 0 <= int(slot_index) < len(deck_ids):
            target_slot = int(slot_index)
        else:
            for idx, d_cid in enumerate(deck_ids):
                if d_cid == cid_str and idx not in watched_slots:
                    target_slot = idx
                    break
            if target_slot is None:
                for idx, d_cid in enumerate(deck_ids):
                    if d_cid == cid_str:
                        target_slot = idx
                        break

        already_counted = target_slot is None or target_slot in watched_slots
        if target_slot is not None and not already_counted:
            watched_slots.add(target_slot)
            watched_ids = [str(x) for x in (session_obj.watched_clip_ids or [])]
            if cid_str not in watched_ids:
                watched_ids.append(cid_str)
            session_obj.watched_clip_ids = watched_ids
            session_obj.watched_slot_indices = sorted(watched_slots)
            session_obj.watched_count = carried + len(watched_slots)
            session_obj.save(
                update_fields=[
                    "watched_clip_ids",
                    "watched_slot_indices",
                    "watched_count",
                    "updated_at",
                ]
            )

        # Count at most 1 view per authenticated user per clip per Fajr day (never unauthenticated)
        view_dedup_key = f"barakah:clip_view:{user.id}:{clip.id}:{cycle_date.isoformat()}"
        if not already_counted or cache.add(view_dedup_key, 1, timeout=86400):
            cache.set(view_dedup_key, 1, timeout=86400)
            Clip.objects.filter(id=clip.id).update(views_count=F("views_count") + 1)

        watched_today = session_obj.watched_count
        effective_limit = session_obj.effective_limit
        is_caught_up = session_obj.is_caught_up

    remaining = max(0, effective_limit - watched_today)
    return {
        "status": "ok",
        "authenticated": True,
        "clip_id": cid_str,
        "slot_index": target_slot,
        "already_counted": already_counted,
        "watched_today": watched_today,
        "effective_limit": effective_limit,
        "remaining_today": remaining,
        "is_caught_up": is_caught_up,
    }


@feed_router.post("/extend")
@rate_limit("feed_extend", limit=20, window_seconds=60)
def extend_daily_watch_session(
    request: HttpRequest,
    extra_clips: int = 10,
    tz: str = "",
):
    """
    Appends up to `+10` extra slots onto today's `DailyWatchSession` inside a row-locked
    transaction, strictly capped at `MAX_DAILY_EXTRA_QUOTA` (+20 extra clips per Fajr cycle).
    """
    user = require_authenticated_user(request)
    safe_extra = max(1, min(int(extra_clips), 10))

    with transaction.atomic():
        session_obj = get_or_create_fajr_watch_session(user, tz_name=tz, for_update=True)
        current_extra = int(session_obj.extra_quota_granted)
        remaining_extendable = max(0, MAX_DAILY_EXTRA_QUOTA - current_extra)
        if remaining_extendable <= 0:
            raise StructuredAPIError(
                status_code=400,
                code="DAILY_EXTENSION_LIMIT_REACHED",
                message=(
                    f"You've already unlocked the maximum +{MAX_DAILY_EXTRA_QUOTA} extra clips for today. "
                    "Your mindful feed resets at Fajr."
                ),
            )

        granted = min(safe_extra, remaining_extendable)
        session_obj.extra_quota_granted = current_extra + granted
        session_obj.save(update_fields=["extra_quota_granted", "updated_at"])

        cycle_date, _ = compute_current_fajr_cycle(tz)
        catalog_ids = _get_ranked_catalog_ids(
            Clip.objects.filter(
                verification_status=Clip.VerificationStatus.APPROVED,
                format__in=[Clip.FormatChoices.REEL, Clip.FormatChoices.POST],
            )
            .filter(~Q(video_url="") | ~Q(poster_url=""))
            .order_by("-created_at"),
            user=user,
            cycle_date=cycle_date,
            effective_limit=session_obj.effective_limit,
            tz_name=tz,
        )
        deck_ids, watched_slots, carried = _sync_user_daily_deck(
            session_obj,
            catalog_ids=catalog_ids,
            effective_limit=session_obj.effective_limit,
        )

        watched_total = carried + len(watched_slots)
        effective_limit = session_obj.effective_limit
        extra_granted_total = session_obj.extra_quota_granted
        is_caught_up = session_obj.is_caught_up

    remaining = max(0, effective_limit - watched_total)
    return {
        "status": "extended",
        "authenticated": True,
        "user": user.username,
        "extra_clips_added": granted,
        "extra_quota_granted": extra_granted_total,
        "max_daily_extra_quota": MAX_DAILY_EXTRA_QUOTA,
        "can_extend_today": extra_granted_total < MAX_DAILY_EXTRA_QUOTA,
        "effective_limit": effective_limit,
        "total_deck_count": len(deck_ids),
        "watched_today": watched_total,
        "remaining_today": remaining,
        "is_caught_up": is_caught_up,
    }


@feed_router.post("/refresh")
@rate_limit("feed_refresh", limit=30, window_seconds=60)
def refresh_daily_feed(
    request: HttpRequest,
    tab: Literal["explore", "following"] = "explore",
    tz: str = "",
):
    """
    Pull-to-Refresh at the top of the Home Feed (inside a row-locked transaction):
    - Costs 0 daily quota: preserves `watched_today` cleanly by banking completed slots into
      `carried_watched_count` and rotating the remaining unwatched slots with fresh, unseen clips first.
    - Guarantees the new slot 0 differs from the previous top clip whenever >= 2 clips exist.
    """
    refresh_seed = random.randint(1000, 999999)
    user = get_optional_user(request)
    if not user or not user.is_email_verified or tab == "following":
        return {
            "status": "refreshed",
            "authenticated": bool(user and user.is_email_verified),
            "tab": tab,
            "refresh_seed": refresh_seed,
        }

    cycle_date, _ = compute_current_fajr_cycle(tz)
    # Read and rank outside the write transaction so DB locks are held for milliseconds only
    preview_session = get_or_create_fajr_watch_session(user, tz_name=tz, for_update=False)
    old_top_id = (
        str(preview_session.session_deck_ids[0])
        if preview_session.session_deck_ids
        else ""
    )
    base_refresh_qs = (
        Clip.objects.filter(
            verification_status=Clip.VerificationStatus.APPROVED,
            format__in=[Clip.FormatChoices.REEL, Clip.FormatChoices.POST],
        )
        .filter(~Q(video_url="") | ~Q(poster_url=""))
        .order_by("-created_at")
    )
    ranked_ids = _get_ranked_catalog_ids(
        base_refresh_qs,
        user=user,
        cycle_date=cycle_date,
        effective_limit=preview_session.effective_limit,
        seed_override=refresh_seed,
        tz_name=tz,
        avoid_first_id=old_top_id,
    )

    with transaction.atomic():
        session_obj = get_or_create_fajr_watch_session(user, tz_name=tz, for_update=True)
        old_deck, watched_slots, carried = _sync_user_daily_deck(
            session_obj,
            catalog_ids=ranked_ids,
            effective_limit=session_obj.effective_limit,
        )

        new_carried = carried + len(watched_slots)
        remaining = max(0, session_obj.effective_limit - new_carried)
        watched_id_set = {str(x) for x in (session_obj.watched_clip_ids or [])}
        # Keep personalized ranking order while prioritizing unseen clips first
        unseen_ranked = [cid for cid in ranked_ids if cid not in watched_id_set]
        seen_ranked = [cid for cid in ranked_ids if cid in watched_id_set]
        fresh_pool = unseen_ranked + seen_ranked

        if len(fresh_pool) > 1 and old_top_id and fresh_pool[0] == old_top_id:
            for swap_idx in range(1, len(fresh_pool)):
                if fresh_pool[swap_idx] != old_top_id:
                    fresh_pool[0], fresh_pool[swap_idx] = (
                        fresh_pool[swap_idx],
                        fresh_pool[0],
                    )
                    break

        new_deck = _build_deck_ids([], fresh_pool, remaining)
        session_obj.session_deck_ids = new_deck
        session_obj.carried_watched_count = new_carried
        session_obj.watched_slot_indices = []
        session_obj.watched_count = new_carried
        session_obj.save(
            update_fields=[
                "session_deck_ids",
                "carried_watched_count",
                "watched_slot_indices",
                "watched_count",
                "updated_at",
            ]
        )
        effective_limit = session_obj.effective_limit
        is_caught_up = session_obj.is_caught_up

    return {
        "status": "refreshed",
        "authenticated": True,
        "tab": "explore",
        "refresh_seed": refresh_seed,
        "watched_today": new_carried,
        "remaining_today": remaining,
        "total_deck_count": len(new_deck),
        "effective_limit": effective_limit,
        "is_caught_up": is_caught_up,
    }
