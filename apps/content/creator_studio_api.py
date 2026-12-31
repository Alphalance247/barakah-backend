"""
Dedicated Verified Creator Studio API (/api/v1/creator-studio/).

Strictly separated from the general community upload flow (`/api/v1/content/`):
- Only accounts explicitly provisioned with `is_verified_creator=True` can authenticate or upload here.
- No daily file or post limits; bypasses Gemini AI moderation and human review queues entirely.
- Still enforces real binary validation, 100 MB file cap, EXIF stripping, and the 3-minute (180s)
  auto-trim cap via `probe_and_normalize`, then immediately publishes live via `publish()` so every
  upload gets public S3/CloudFront URLs, auto poster/thumbnail extraction, and adaptive HLS streaming.
"""
from typing import Literal
import uuid

from django.conf import settings
from django.contrib.auth import login as django_login, logout as django_logout
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import F
from django.http import HttpRequest, HttpResponse
from django.utils import timezone
from ninja import File, Router, Schema, UploadedFile
from pydantic import Field

from apps.accounts.api import (
    StructuredAPIError,
    _clear_auth_cookies,
    _set_auth_cookie,
)
from apps.accounts.auth import (
    create_access_token,
    get_optional_user,
    require_authenticated_user,
)
from apps.accounts.models import User
from apps.common.cdn import resolve_cdn_poster_url, resolve_cdn_video_url
from apps.common.ratelimit import check_rate_limit, rate_limit
from apps.common.validators import (
    MAX_UPLOAD_FILE_BYTES,
    clean_avatar_url,
    parse_uuid_or_none,
    validate_uploaded_media,
)
from apps.content.models import Clip, ClipUploadAttachment, UploadedMedia
from apps.content.schemas import DiscardUploadsInput, DiscardUploadsOutput
from apps.moderation.media import probe_and_normalize
from apps.moderation.services import (
    get_media_preview_url,
    publish,
    purge_quarantined_media,
    save_to_quarantine,
)

creator_studio_router = Router()

MAX_STUDIO_DISCARD_IDS = 20


class StudioLoginInput(Schema):
    email: str = Field(..., min_length=3, max_length=254)
    password: str = Field(..., min_length=1, max_length=200)


class StudioCreatorPayload(Schema):
    id: str
    username: str
    full_name: str
    badge_title: str = ""
    specialty: str = ""
    avatar_url: str = ""
    is_verified_creator: bool = True
    uploads_count: int = 0


class StudioPublishInput(Schema):
    format: Literal["REEL", "POST"] = "REEL"
    aspect_ratio: Literal["9:16", "1:1", "fill", "fit"] = "fill"
    title: str = Field(default="", max_length=200)
    caption: str = Field(..., min_length=1, max_length=1000)
    upload_ids: list[str] = Field(..., min_length=1, max_length=10)
    topics: list[str] = Field(default_factory=lambda: ["Quran Tadabbur"])
    scholar_name: str = Field(default="", max_length=150)
    quran_reference: str = Field(default="", max_length=140)
    audio_track: str = Field(default="", max_length=200)
    location_name: str = Field(default="", max_length=160)
    allow_tadabbur: bool = True
    share_global_explore: bool = True


class StudioPublishedClipOutput(Schema):
    status: str
    clip_id: str
    format: str
    title: str
    caption: str
    category_label: str
    duration_seconds: int
    verification_status: str
    creator_username: str
    poster_url: str = ""
    video_url: str = ""
    clip_path: str
    message: str


class StudioRecentClipItem(Schema):
    id: str
    format: str
    title: str
    caption: str
    category_label: str
    duration_seconds: int
    verification_status: str
    poster_url: str = ""
    views_count: int = 0
    likes_count: int = 0
    created_at_iso: str
    clip_path: str


def _is_active_verified_creator(user: User | None) -> bool:
    return bool(
        user
        and user.is_active
        and user.is_verified_creator
        and user.trust_level != User.TrustLevel.SUSPENDED
    )


def _require_verified_creator(request: HttpRequest) -> User:
    user = require_authenticated_user(request)
    if not _is_active_verified_creator(user):
        raise StructuredAPIError(
            status_code=403,
            code="VERIFIED_CREATOR_REQUIRED",
            message="This upload studio is restricted to verified creator accounts.",
        )
    return user


def _build_studio_creator(user: User) -> StudioCreatorPayload:
    return StudioCreatorPayload(
        id=str(user.id),
        username=user.username,
        full_name=user.full_name,
        badge_title=user.badge_title or "Verified Creator",
        specialty=user.specialty or "",
        avatar_url=clean_avatar_url(user.avatar_url),
        is_verified_creator=bool(user.is_verified_creator),
        uploads_count=int(user.uploads_count or 0),
    )


@creator_studio_router.post("/login")
@rate_limit("creator_studio_login_ip", limit=10, window_seconds=60)
def studio_login(request: HttpRequest, response: HttpResponse, payload: StudioLoginInput):
    """
    Dedicated email + password login for Verified Creator Studio.
    Returns a neutral 401 whether the account does not exist, the password is wrong,
    or the account does not hold verified creator status.
    """
    normalized_email = payload.email.strip().lower()
    allowed, _, retry_after = check_rate_limit(
        request,
        scope="creator_studio_login_email",
        limit=8,
        window_seconds=60,
        key_override=f"studio_email:{normalized_email}",
    )
    if not allowed:
        raise StructuredAPIError(
            status_code=429,
            code="RATE_LIMITED",
            message=f"Too many login attempts. Please wait {retry_after} seconds and try again.",
        )

    user = User.objects.filter(email__iexact=normalized_email, is_active=True).first()
    if (
        not user
        or not user.check_password(payload.password)
        or not _is_active_verified_creator(user)
    ):
        raise StructuredAPIError(
            status_code=401,
            code="INVALID_CREDENTIALS",
            message="Invalid creator credentials or account does not have studio access.",
        )

    if not user.is_email_verified:
        user.is_email_verified = True
        user.save(update_fields=["is_email_verified"])

    django_login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    token = create_access_token(user)
    _set_auth_cookie(response, token)

    return {
        "status": "authenticated",
        "creator": _build_studio_creator(user).model_dump(),
    }


@creator_studio_router.get("/session")
def studio_session(request: HttpRequest):
    """Checks whether the caller currently holds an active Verified Creator session."""
    user = get_optional_user(request)
    if not _is_active_verified_creator(user):
        return {"authenticated": False, "creator": None}
    assert user is not None
    return {
        "authenticated": True,
        "creator": _build_studio_creator(user).model_dump(),
    }


@creator_studio_router.post("/logout")
def studio_logout(request: HttpRequest, response: HttpResponse):
    """Logs out of Verified Creator Studio and revokes existing JWTs."""
    user = get_optional_user(request)
    if user:
        User.objects.filter(id=user.id).update(token_version=F("token_version") + 1)
    django_logout(request)
    _clear_auth_cookies(response)
    return {"status": "logged_out"}


@creator_studio_router.post("/upload-media")
def studio_upload_media(request: HttpRequest, file: UploadedFile = File(...)):
    """
    Verified Creator unlimited media upload endpoint.
    No daily file cap; enforces real binary validation and the 100 MB file size ceiling.
    """
    user = _require_verified_creator(request)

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

    saved_key = save_to_quarantine(user.id, file, canonical_ext)
    mime = getattr(file, "content_type", "") or (
        "video/mp4" if media_kind == "video" else "image/jpeg"
    )
    upload = UploadedMedia.objects.create(
        owner=user,
        storage_key=saved_key,
        media_type=media_kind,
        mime=mime[:100],
        size_bytes=int(getattr(file, "size", 0) or 0),
        status=UploadedMedia.Status.UPLOADED,
    )

    return {
        "status": "uploaded",
        "upload_id": str(upload.id),
        "media_type": media_kind,
        "size_bytes": upload.size_bytes,
        "preview_url": get_media_preview_url(
            upload, viewer_user_id=str(user.id), request=request
        ),
    }


@creator_studio_router.post("/discard-uploads", response=DiscardUploadsOutput)
def studio_discard_uploads(request: HttpRequest, payload: DiscardUploadsInput):
    """Releases unsubmitted studio uploads if the creator removes files before publishing."""
    user = _require_verified_creator(request)
    parsed_ids: list[uuid.UUID] = []
    for raw_id in payload.upload_ids[:MAX_STUDIO_DISCARD_IDS]:
        uid = parse_uuid_or_none(raw_id)
        if uid is not None and uid not in parsed_ids:
            parsed_ids.append(uid)
    if not parsed_ids:
        return DiscardUploadsOutput(discarded=0)

    uploads = list(
        UploadedMedia.objects.filter(
            id__in=parsed_ids,
            owner=user,
            status=UploadedMedia.Status.UPLOADED,
        )
    )
    discarded = purge_quarantined_media(uploads, reason="verified creator discarded upload batch")
    return DiscardUploadsOutput(discarded=discarded)


@creator_studio_router.post("/publish", response=StudioPublishedClipOutput)
def studio_publish_clip(request: HttpRequest, payload: StudioPublishInput):
    """
    Verified Creator direct-publish endpoint:
    - Unlimited posts per day.
    - Bypasses Gemini AI verification and human review queues entirely.
    - Runs S1 technical normalization (EXIF strip + real duration + 3-minute / 180s auto-trim),
      then calls `publish()` immediately so the clip goes live with S3/CloudFront URLs,
      auto-generated thumbnails/posters, and adaptive HLS streaming.
    """
    user = _require_verified_creator(request)

    clean_caption = payload.caption.strip()
    if not clean_caption:
        raise StructuredAPIError(
            status_code=400,
            code="CAPTION_REQUIRED",
            message="Please add a caption or reflection before publishing.",
            field_errors={"caption": "Caption cannot be empty."},
        )

    clean_topics = [t.strip() for t in (payload.topics or []) if t.strip()]
    if not clean_topics:
        raise StructuredAPIError(
            status_code=400,
            code="TOPICS_REQUIRED",
            message="Please choose at least one topic.",
            field_errors={"topics": "Choose at least one topic."},
        )

    parsed_ids: list[uuid.UUID] = []
    for raw_id in payload.upload_ids:
        uid = parse_uuid_or_none(raw_id)
        if uid is None:
            raise StructuredAPIError(
                status_code=400,
                code="INVALID_UPLOAD_ID",
                message="One of the uploaded files is invalid. Please upload your media again.",
            )
        if uid not in parsed_ids:
            parsed_ids.append(uid)

    first_topic = clean_topics[0].lower()
    filter_key = "quran"
    for candidate in ("prayer", "duas", "akhlaq", "seerah", "tazkiyah", "quran"):
        if candidate in first_topic:
            filter_key = candidate
            break

    with transaction.atomic():
        owned_uploads = list(
            UploadedMedia.objects.select_for_update().filter(
                id__in=parsed_ids,
                owner=user,
                status=UploadedMedia.Status.UPLOADED,
            )
        )
        upload_by_id = {u.id: u for u in owned_uploads}
        if len(upload_by_id) != len(parsed_ids):
            raise StructuredAPIError(
                status_code=400,
                code="UPLOAD_NOT_OWNED_OR_USED",
                message="Your uploaded media could not be attached. Please re-upload your file and try again.",
            )

        ordered_uploads = [upload_by_id[uid] for uid in parsed_ids]
        has_video = any(
            u.media_type == UploadedMedia.MediaType.VIDEO for u in ordered_uploads
        )
        resolved_format = (
            Clip.FormatChoices.REEL if has_video else Clip.FormatChoices.POST
        )
        if resolved_format == Clip.FormatChoices.REEL and len(ordered_uploads) > 1:
            ordered_uploads = [
                next(
                    u
                    for u in ordered_uploads
                    if u.media_type == UploadedMedia.MediaType.VIDEO
                )
            ]

    # S1 technical normalization only (EXIF strip, ffprobe duration, 180s auto-trim) — NO AI check
    max_cap = int(getattr(settings, "BARAKAH_MAX_CLIP_DURATION_SECONDS", 180))
    for upload in ordered_uploads:
        probe = probe_and_normalize(upload)
        if not probe.ok:
            raise StructuredAPIError(
                status_code=400,
                code="INVALID_MEDIA_FILE",
                message=probe.error or "This media file could not be processed. Please try a different file.",
            )

    measured_secs = 1
    if resolved_format == Clip.FormatChoices.REEL and ordered_uploads[0].duration_ms:
        measured_secs = max(
            1, min(max_cap, int(round(ordered_uploads[0].duration_ms / 1000)))
        )

    clean_title = (payload.title.strip() or clean_caption)[:200]
    with transaction.atomic():
        clip = Clip.objects.create(
            creator=user,
            format=resolved_format,
            aspect_ratio=payload.aspect_ratio,
            title=clean_title[:75] if not payload.title.strip() else clean_title,
            caption=clean_caption,
            duration_seconds=measured_secs,
            filter_key=filter_key,
            category_label=clean_topics[0],
            topic_tags=clean_topics,
            scholar_name=payload.scholar_name.strip()[:150],
            quran_reference=payload.quran_reference.strip()[:140],
            audio_track=payload.audio_track.strip()[:200],
            location_name=payload.location_name.strip()[:160],
            allow_tadabbur=payload.allow_tadabbur,
            share_global_explore=payload.share_global_explore,
            ai_audio_transcription=False,
            verification_status=Clip.VerificationStatus.PROCESSING,
            verification_step="finalising",
            step_started_at=timezone.now(),
        )
        for idx, upload in enumerate(ordered_uploads):
            ClipUploadAttachment.objects.create(
                clip=clip, media=upload, order_index=idx
            )
            upload.status = UploadedMedia.Status.ATTACHED
            upload.save(update_fields=["status", "updated_at"])

    # Publish immediately to public storage + HLS packaging (completely bypassing Gemini AI review)
    published_clip = publish(clip, by=f"verified_creator:{user.id}")

    return StudioPublishedClipOutput(
        status="published",
        clip_id=str(published_clip.id),
        format=published_clip.format,
        title=published_clip.title,
        caption=published_clip.caption,
        category_label=published_clip.category_label,
        duration_seconds=published_clip.duration_seconds,
        verification_status=published_clip.verification_status,
        creator_username=user.username,
        poster_url=resolve_cdn_poster_url(published_clip.resolved_poster_url),
        video_url=resolve_cdn_video_url(published_clip.resolved_video_url, request),
        clip_path=f"/clip/{published_clip.id}",
        message="Published live to the feed immediately.",
    )


@creator_studio_router.get("/recent", response=list[StudioRecentClipItem])
def studio_recent_clips(request: HttpRequest):
    """Returns the verified creator's 30 most recent published clips."""
    user = _require_verified_creator(request)
    clips = list(
        Clip.objects.filter(
            creator=user,
            verification_status=Clip.VerificationStatus.APPROVED,
        ).order_by("-created_at")[:30]
    )
    return [
        StudioRecentClipItem(
            id=str(c.id),
            format=c.format,
            title=c.title or c.caption[:75],
            caption=c.caption,
            category_label=c.category_label,
            duration_seconds=int(c.duration_seconds or 0),
            verification_status=c.verification_status,
            poster_url=resolve_cdn_poster_url(c.resolved_poster_url),
            views_count=int(c.views_count or 0),
            likes_count=int(c.likes_count or 0),
            created_at_iso=c.created_at.isoformat(),
            clip_path=f"/clip/{c.id}",
        )
        for c in clips
    ]
