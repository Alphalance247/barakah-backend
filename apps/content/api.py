"""
Database-backed API endpoints for 2-Step Content Upload (/api/v1/content/)
and Topic Library Discovery, Filtering & Sorting (/api/v1/library/).
"""
from datetime import timedelta
import logging
import re
import uuid
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.storage import default_storage
from django.db import IntegrityError, transaction
from django.db.models import F, Q, QuerySet
from django.http import HttpRequest, HttpResponse
from django.utils import timezone
from ninja import File, Router, UploadedFile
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
from apps.common.validators import (
    MAX_UPLOAD_FILE_BYTES,
    clean_avatar_url,
    parse_uuid_or_none,
    validate_uploaded_media,
)
from apps.feed.api import slugify_scholar_name
from apps.feed.schemas import FeedClipSchema
from apps.interactions.models import ClipLike, ClipReshare, Collection, SavedClip
from apps.moderation.feedback import (
    build_progress_steps,
    build_rejection_feedback,
    estimate_remaining_seconds,
)
from apps.moderation.models import Appeal, ReviewTask
from apps.moderation.schemas import (
    AppealInput,
    SubmissionStatusResponseSchema,
    SubmissionSummaryItemSchema,
)
from apps.moderation.services import (
    get_media_preview_url,
    purge_quarantined_media,
    save_to_quarantine,
    send_to_review,
)
from apps.moderation.tasks import enqueue_verification
from apps.moderation.trust import (
    count_posts_last_24h,
    count_uploads_last_24h,
    get_daily_post_limit,
    get_daily_upload_limit,
)
from .models import Clip, ClipMediaAsset, ClipUploadAttachment, UploadedMedia
from .schemas import (
    DeleteClipOutput,
    DiscardUploadsInput,
    DiscardUploadsOutput,
    SubmitClipInput,
    SubmitClipOutput,
    LibraryResponseSchema,
    LibraryPopularClipSchema,
    LibraryExploreClipSchema,
    PopularThisWeekClipSchema,
    PopularThisWeekResponseSchema,
    LibraryWatchResponseSchema,
    ClipSharePreviewSchema,
)

logger = logging.getLogger(__name__)

content_router = Router()
library_router = Router()

# Upper bound on ids accepted by /discard-uploads. Matches the schema's cap and
# keeps a hostile caller from sending an unbounded id list.
MAX_DISCARD_UPLOAD_IDS = 20

# How long a creator-deleted post is retained before `purge_deleted_clips`
# destroys it. The post is invisible to everyone for the whole window; this is
# only how long an undo stays possible.
CLIP_DELETE_GRACE_DAYS = 30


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
            # Short Clips filter: Vertical Reels <= 180s (3 minutes)
            max_cap = getattr(settings, "BARAKAH_MAX_CLIP_DURATION_SECONDS", 180)
            qs = qs.filter(format=Clip.FormatChoices.REEL, duration_seconds__lte=max_cap)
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
@rate_limit("content_upload_media", limit=60, window_seconds=60)
def upload_clip_media(request: HttpRequest, file: UploadedFile = File(...)):
    """
    Protected Multipart Endpoint:
    - Requires a verified email and enforces trust-level daily upload quotas (§6.6).
    - Validates real binary contents (Pillow decode / MP4-MOV-WebM magic bytes) and 50 MB limit.
    - Stores strictly in PRIVATE quarantine storage (never public CloudFront until approved, fixes G1).
    - Creates an `UploadedMedia` record owned by the caller and returns `upload_id` (fixes G3).
    """
    user = require_authenticated_user(request)
    if not user.is_email_verified:
        raise StructuredAPIError(
            status_code=403,
            code="EMAIL_NOT_VERIFIED",
            message="Please verify your email address before uploading content.",
        )

    daily_limit = get_daily_upload_limit(user)
    if user.trust_level == User.TrustLevel.SUSPENDED or daily_limit <= 0:
        raise StructuredAPIError(
            status_code=403,
            code="UPLOADS_SUSPENDED",
            message="Uploading is currently paused for your account due to active community guideline strikes.",
        )
    # NOTE: this is the abuse ceiling in FILES, not the posting rule. The rule a
    # person experiences ("how many posts a day") is enforced in `/submit`,
    # counted in posts, so that a 10-image carousel costs one post and not ten.
    if count_uploads_last_24h(user) >= daily_limit:
        raise StructuredAPIError(
            status_code=429,
            code="DAILY_UPLOAD_LIMIT_REACHED",
            message=f"You've reached your daily upload limit ({daily_limit} files per 24 hours). Please try again tomorrow.",
        )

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


@content_router.post("/discard-uploads", response=DiscardUploadsOutput)
@rate_limit("content_discard_uploads", limit=30, window_seconds=60)
def discard_uploads(request: HttpRequest, payload: DiscardUploadsInput):
    """
    Protected Endpoint: Releases caller-owned quarantined files that will never
    be submitted.

    A multi-image carousel uploads one file at a time. If any file fails, the
    ones already accepted used to be stranded in quarantine as `UPLOADED` rows
    that still counted against the uploader's daily file ceiling for 24 hours,
    so every retry made the next attempt more likely to fail. The client calls
    this to hand those files back.

    Only ever touches rows the caller owns that are still `UPLOADED` — media
    already attached to a submission or published is never affected, so this
    cannot be used to delete content out from under moderation.
    """
    user = require_authenticated_user(request)

    parsed_ids: list[uuid.UUID] = []
    for raw_id in payload.upload_ids[:MAX_DISCARD_UPLOAD_IDS]:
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
    discarded = purge_quarantined_media(uploads, reason="client discarded upload batch")
    return DiscardUploadsOutput(discarded=discarded)


@content_router.post("/submit", response=SubmitClipOutput)
@rate_limit("content_submit", limit=40, window_seconds=60)
def submit_clip_for_verification(request: HttpRequest, payload: SubmitClipInput):
    """
    Protected Endpoint: Attaches caller-owned quarantined `upload_ids` to a new `Clip`
    with `verification_status=PROCESSING`, queues automated verification, and returns a truthful message.
    """
    user = require_authenticated_user(request)
    if not user.is_email_verified:
        raise StructuredAPIError(
            status_code=403,
            code="EMAIL_NOT_VERIFIED",
            message="Please verify your email address before submitting content.",
        )
    if user.trust_level == User.TrustLevel.SUSPENDED:
        raise StructuredAPIError(
            status_code=403,
            code="UPLOADS_SUSPENDED",
            message="Uploading is currently paused for your account.",
        )

    # The posting rule, counted in posts. A carousel costs one slot no matter
    # how many images it carries.
    post_limit = get_daily_post_limit(user)
    if post_limit <= 0:
        raise StructuredAPIError(
            status_code=403,
            code="UPLOADS_SUSPENDED",
            message="Uploading is currently paused for your account.",
        )
    if count_posts_last_24h(user) >= post_limit:
        raise StructuredAPIError(
            status_code=429,
            code="DAILY_POST_LIMIT_REACHED",
            message=(
                f"You've shared {post_limit} posts in the last 24 hours. "
                "Please come back tomorrow, in sha Allah."
            ),
        )

    clean_caption = payload.caption.strip()
    if not clean_caption:
        raise StructuredAPIError(
            status_code=400,
            code="CAPTION_REQUIRED",
            message="Please add a short caption or reflection before submitting.",
            field_errors={"caption": "Caption cannot be empty."},
        )

    clean_topics = [t.strip() for t in (payload.topics or []) if t.strip()]
    if not clean_topics:
        raise StructuredAPIError(
            status_code=400,
            code="TOPICS_REQUIRED",
            message="Please select at least one topic for your upload.",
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
        has_video = any(u.media_type == UploadedMedia.MediaType.VIDEO for u in ordered_uploads)
        # Always derive Clip.format strictly from actual uploaded media types so photo uploads
        # are never misclassified as Reels even if the client tab defaulted to "REEL".
        resolved_format = (
            Clip.FormatChoices.REEL if has_video else Clip.FormatChoices.POST
        )
        if resolved_format == Clip.FormatChoices.REEL and len(ordered_uploads) > 1:
            ordered_uploads = [
                next(u for u in ordered_uploads if u.media_type == UploadedMedia.MediaType.VIDEO)
            ]

        clip = Clip.objects.create(
            creator=user,
            format=resolved_format,
            aspect_ratio=payload.aspect_ratio,
            title=clean_caption[:75],
            caption=clean_caption,
            # Duration will be measured & set by server S1 probe (fixes G2)
            duration_seconds=1,
            filter_key=filter_key,
            category_label=clean_topics[0],
            topic_tags=clean_topics,
            scholar_name="",
            quran_reference=payload.quran_reference.strip(),
            audio_track=payload.audio_track.strip(),
            location_name=payload.location_name.strip(),
            allow_tadabbur=payload.allow_tadabbur,
            share_global_explore=payload.share_global_explore,
            ai_audio_transcription=payload.ai_audio_transcription,
            verification_status=Clip.VerificationStatus.PROCESSING,
            verification_step="file_check",
            step_started_at=timezone.now(),
        )

        for idx, upload in enumerate(ordered_uploads):
            ClipUploadAttachment.objects.create(clip=clip, media=upload, order_index=idx)
            upload.status = UploadedMedia.Status.ATTACHED
            upload.save(update_fields=["status", "updated_at"])

        transaction.on_commit(lambda: enqueue_verification(str(clip.id)))

    return SubmitClipOutput(
        submission_id=str(clip.id),
        verification_status=clip.verification_status,
        verification_step=clip.verification_step,
        message="Thanks! We're checking your upload. This usually takes a few minutes.",
    )


SUBMISSION_STATUS_LABELS: dict[str, str] = {
    Clip.VerificationStatus.PROCESSING: "Checking",
    Clip.VerificationStatus.PENDING: "Under review",
    Clip.VerificationStatus.NEEDS_REVIEW: "Under review",
    Clip.VerificationStatus.AUTO_REJECTED: "Possible problem: being checked",
    Clip.VerificationStatus.APPROVED: "Live",
    Clip.VerificationStatus.REJECTED: "Not approved",
    Clip.VerificationStatus.HIDDEN_PENDING_REVIEW: "Under review",
    Clip.VerificationStatus.REMOVED: "Removed",
    Clip.VerificationStatus.DRAFT: "Needs attention",
}


@content_router.get("/submissions", response=list[SubmissionSummaryItemSchema])
@rate_limit("content_submissions_list", limit=90, window_seconds=60)
def list_my_submissions(request: HttpRequest):
    """Protected Endpoint: Returns the logged-in user's uploads with live verification status chips."""
    user = require_authenticated_user(request)
    clips = list(
        Clip.objects.filter(creator=user)
        .prefetch_related("upload_attachments__media")
        .order_by("-created_at")[:50]
    )
    items: list[SubmissionSummaryItemSchema] = []
    for c in clips:
        thumb = resolve_cdn_poster_url(c.resolved_poster_url)
        if not thumb:
            first_att = c.upload_attachments.order_by("order_index").first()
            if first_att:
                thumb = get_media_preview_url(
                    first_att.media, viewer_user_id=str(user.id), request=request
                )
        items.append(
            SubmissionSummaryItemSchema(
                id=str(c.id),
                title=c.title or c.caption[:60],
                format=c.format,
                status=c.verification_status,
                status_label=SUBMISSION_STATUS_LABELS.get(
                    c.verification_status, c.verification_status.title()
                ),
                step=c.verification_step or "",
                thumbnail_url=thumb,
                rejection_code=c.rejection_code or "",
                rejection_final=bool(c.rejection_final),
                created_at_iso=c.created_at.isoformat(),
            )
        )
    return items


@content_router.get("/submissions/{clip_id}", response=SubmissionStatusResponseSchema)
@rate_limit("content_submission_status", limit=180, window_seconds=60)
def get_my_submission_status(request: HttpRequest, clip_id: str):
    """
    Protected Owner-Only Endpoint (R-2 & R-3):
    Returns live server-driven verification steps, time estimate, and (when flagged/rejected)
    the structured rejection feedback card. Never leaks AI scores or internal notes.
    """
    user = require_authenticated_user(request)
    clip_uuid = parse_uuid_or_none(clip_id)
    if clip_uuid is None:
        raise StructuredAPIError(status_code=404, code="SUBMISSION_NOT_FOUND", message="Submission not found.")

    clip = (
        Clip.objects.filter(id=clip_uuid, creator=user)
        .prefetch_related("upload_attachments__media")
        .first()
    )
    if not clip:
        raise StructuredAPIError(status_code=404, code="SUBMISSION_NOT_FOUND", message="Submission not found.")

    attachments = list(clip.upload_attachments.order_by("order_index"))
    is_image_post = clip.format == Clip.FormatChoices.POST or (
        bool(attachments) and attachments[0].media.media_type == UploadedMedia.MediaType.IMAGE
    )
    media_urls = [
        get_media_preview_url(att.media, viewer_user_id=str(user.id), request=request)
        for att in attachments
    ]
    thumbnail_url = resolve_cdn_poster_url(clip.resolved_poster_url) or (
        media_urls[0] if media_urls else ""
    )
    preview_for_rejection = media_urls[0] if media_urls else resolve_cdn_video_url(
        clip.resolved_video_url, request=request
    )

    steps = build_progress_steps(
        is_image_post=is_image_post,
        current_step=clip.verification_step or "file_check",
        status=clip.verification_status,
    )
    eta = estimate_remaining_seconds(
        clip.verification_step or "file_check", clip.verification_status
    )
    rejection = build_rejection_feedback(clip, preview_url=preview_for_rejection)

    return SubmissionStatusResponseSchema(
        id=str(clip.id),
        title=clip.title or clip.caption[:60],
        caption=clip.caption,
        format=clip.format,
        status=clip.verification_status,
        step=clip.verification_step or "",
        steps=steps,
        step_started_at=clip.step_started_at.isoformat() if clip.step_started_at else None,
        eta_seconds=eta,
        is_image_post=is_image_post,
        media_count=len(attachments),
        thumbnail_url=thumbnail_url,
        media_urls=media_urls,
        public_url=f"/feed?clip={clip.id}" if clip.verification_status == Clip.VerificationStatus.APPROVED else "",
        rejection=rejection,
        created_at_iso=clip.created_at.isoformat(),
    )


@content_router.post("/submissions/{clip_id}/appeal")
@rate_limit("content_submission_appeal", limit=10, window_seconds=300)
def submit_clip_appeal(request: HttpRequest, clip_id: str, payload: AppealInput):
    """
    Protected Endpoint (§6.9): Requests a one-time second review by a different human reviewer
    for any final rejection (excluding DUPLICATE_REJECTED and TECHNICAL).
    """
    user = require_authenticated_user(request)
    clip_uuid = parse_uuid_or_none(clip_id)
    if clip_uuid is None:
        raise StructuredAPIError(status_code=404, code="SUBMISSION_NOT_FOUND", message="Submission not found.")

    clip = Clip.objects.filter(id=clip_uuid, creator=user).first()
    if not clip:
        raise StructuredAPIError(status_code=404, code="SUBMISSION_NOT_FOUND", message="Submission not found.")

    if not clip.rejection_final or clip.verification_status not in (
        Clip.VerificationStatus.REJECTED,
        Clip.VerificationStatus.REMOVED,
    ):
        raise StructuredAPIError(
            status_code=400,
            code="APPEAL_NOT_ELIGIBLE",
            message="Only final decisions can be appealed.",
        )

    if (clip.rejection_code or "").upper() in ("DUPLICATE_REJECTED", "TECHNICAL"):
        raise StructuredAPIError(
            status_code=400,
            code="APPEAL_NOT_ELIGIBLE",
            message="This rejection reason is not eligible for a second review.",
        )

    if Appeal.objects.filter(clip=clip).exists():
        raise StructuredAPIError(
            status_code=409,
            code="ALREADY_APPEALED",
            message="You have already requested a second review for this submission.",
        )

    last_done_task = (
        ReviewTask.objects.filter(clip=clip, status=ReviewTask.Status.DONE)
        .select_related("claimed_by")
        .order_by("-done_at")
        .first()
    )
    excluded = last_done_task.claimed_by if last_done_task else None

    with transaction.atomic():
        appeal = Appeal.objects.create(
            clip=clip,
            user=user,
            message=payload.message.strip()[:300],
            status=Appeal.Status.OPEN,
        )
        send_to_review(
            clip,
            kind=ReviewTask.Kind.APPEAL,
            priority=60,
            reviewer_note=f"Uploader appeal: {appeal.message}" if appeal.message else "Uploader requested second review.",
            excluded_reviewer=excluded,
        )

    return {
        "status": "appealed",
        "appeal_id": str(appeal.id),
        "message": "Your request for a second review has been received. A different reviewer will look at it within 24 hours.",
    }


@content_router.delete("/clips/{clip_id}", response=DeleteClipOutput)
@rate_limit("content_delete_clip", limit=30, window_seconds=60)
def delete_my_clip(request: HttpRequest, clip_id: str):
    """
    Protected Owner-Only Endpoint: Removes one of the caller's own posts.

    This is a SOFT delete. The post disappears immediately and completely from
    every feed, profile, library, search result and saved collection, because
    `Clip.objects` filters `deleted_at`. The row and its media are retained for
    a grace period so the creator can undo a mistake, then `purge_deleted_clips`
    destroys them permanently.

    Deleting never blocks on moderation and never erases it. A clip removed
    while under review keeps its ReviewTask, its reports and any resulting
    Strike, so the review still concludes and its outcome still counts. The
    creator does not get to delete their way out of a report.
    """
    user = require_authenticated_user(request)
    clip_uuid = parse_uuid_or_none(clip_id)
    if clip_uuid is None:
        raise StructuredAPIError(
            status_code=404, code="CLIP_NOT_FOUND", message="Post not found."
        )

    with transaction.atomic():
        clip = (
            Clip.all_objects.select_for_update()
            .filter(id=clip_uuid, creator=user)
            .first()
        )
        if clip is None:
            raise StructuredAPIError(
                status_code=404, code="CLIP_NOT_FOUND", message="Post not found."
            )

        if clip.deleted_at is None:
            clip.deleted_at = timezone.now()
            clip.save(update_fields=["deleted_at", "updated_at"])

    purge_after = clip.deleted_at + timedelta(days=CLIP_DELETE_GRACE_DAYS)
    logger.info(
        "Clip %s soft-deleted by creator %s (purge after %s)",
        clip.id,
        user.id,
        purge_after.isoformat(),
    )
    return DeleteClipOutput(
        status="deleted",
        clip_id=str(clip.id),
        deleted_at_iso=clip.deleted_at.isoformat(),
        restore_until_iso=purge_after.isoformat(),
        message="Your post has been removed.",
    )


@content_router.post("/clips/{clip_id}/restore", response=DeleteClipOutput)
@rate_limit("content_restore_clip", limit=30, window_seconds=60)
def restore_my_clip(request: HttpRequest, clip_id: str):
    """
    Protected Owner-Only Endpoint: Undoes a delete inside the grace period.

    Restores the clip exactly as it was, including its verification status, so
    an approved post goes straight back to being live and one still in review
    rejoins the queue where it left off.
    """
    user = require_authenticated_user(request)
    clip_uuid = parse_uuid_or_none(clip_id)
    if clip_uuid is None:
        raise StructuredAPIError(
            status_code=404, code="CLIP_NOT_FOUND", message="Post not found."
        )

    with transaction.atomic():
        clip = (
            Clip.all_objects.select_for_update()
            .filter(id=clip_uuid, creator=user)
            .first()
        )
        if clip is None:
            raise StructuredAPIError(
                status_code=404, code="CLIP_NOT_FOUND", message="Post not found."
            )
        if clip.deleted_at is None:
            return DeleteClipOutput(
                status="restored",
                clip_id=str(clip.id),
                message="This post is already back on your profile.",
            )

        deadline = clip.deleted_at + timedelta(days=CLIP_DELETE_GRACE_DAYS)
        if timezone.now() > deadline:
            raise StructuredAPIError(
                status_code=410,
                code="RESTORE_WINDOW_EXPIRED",
                message=(
                    f"This post was deleted more than {CLIP_DELETE_GRACE_DAYS} days "
                    "ago and can no longer be restored."
                ),
            )

        clip.deleted_at = None
        clip.save(update_fields=["deleted_at", "updated_at"])

    logger.info("Clip %s restored by creator %s", clip.id, user.id)
    return DeleteClipOutput(
        status="restored",
        clip_id=str(clip.id),
        message="Your post is back.",
    )


@content_router.get("/clips/{clip_id}/preview", response=ClipSharePreviewSchema)
@rate_limit("clip_share_preview", limit=180, window_seconds=60)
def get_clip_share_preview(request: HttpRequest, response: HttpResponse, clip_id: str):
    """
    Lightweight public read-only metadata for social link previews (Open Graph / Twitter /
    WhatsApp / Slack) and `/clip/[id]` sharing. Strictly serves APPROVED clips only.
    """
    parsed_id = parse_uuid_or_none(clip_id)
    if parsed_id is None:
        raise StructuredAPIError(
            status_code=404,
            code="CLIP_NOT_FOUND",
            message="This reflection could not be found.",
        )

    clip = (
        Clip.objects.select_related("creator")
        .filter(id=parsed_id, verification_status=Clip.VerificationStatus.APPROVED)
        .first()
    )
    if clip is None:
        raise StructuredAPIError(
            status_code=404,
            code="CLIP_NOT_FOUND",
            message="This reflection is no longer available.",
        )

    raw_video = (clip.resolved_video_url or "").strip()
    is_image_post = clip.format == Clip.FormatChoices.POST or any(
        raw_video.lower().split("?")[0].endswith(ext)
        for ext in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif")
    )
    poster_url = resolve_cdn_poster_url(clip.resolved_poster_url)
    if not poster_url or poster_url.lower().split("?")[0].endswith(".webp"):
        from apps.moderation.media import ensure_clip_poster_url

        poster_url = ensure_clip_poster_url(clip) or poster_url

    thumbnail_url = resolve_cdn_thumbnail_url(clip.thumbnail_url, poster_url or clip.resolved_poster_url)
    image_src = poster_url or (resolve_cdn_poster_url(raw_video) if is_image_post else "")

    creator = clip.creator
    display_name = (
        (creator.full_name or "").strip()
        or (creator.username or "").strip()
        or (clip.scholar_name or "").strip()
        or "Verinoor Member"
    )
    topic_label = (
        (clip.topic_tags[0] if isinstance(clip.topic_tags, list) and clip.topic_tags else "")
        or (clip.category_label or "").strip()
        or (clip.filter_key or "Reflection").replace("_", " ").title()
    )
    title = (clip.title or "").strip() or (clip.caption or "").strip()[:90] or "Beneficial Islamic Reflection"

    response["Cache-Control"] = "public, max-age=300, s-maxage=600"
    return ClipSharePreviewSchema(
        id=str(clip.id),
        title=title,
        caption=(clip.caption or "").strip()[:280],
        topic_label=str(topic_label)[:60],
        filter_key=(clip.filter_key or "quran").strip(),
        scholar=display_name,
        creator_username=(creator.username or "").strip(),
        creator_avatar_url=clean_avatar_url(creator.avatar_url),
        is_verified=True,
        media_type="IMAGE" if is_image_post else "VIDEO",
        duration_seconds=int(clip.duration_seconds or 0),
        duration_label=_format_duration_mmss(int(clip.duration_seconds or 0)),
        poster_url=poster_url,
        thumbnail_url=thumbnail_url,
        image_src=image_src,
        video_url="" if is_image_post else resolve_cdn_video_url(raw_video),
        views_count=int(clip.views_count or 0),
        likes_count=int(clip.likes_count or 0),
        saves_count=int(clip.saves_count or 0),
        created_at_iso=clip.created_at.isoformat() if clip.created_at else "",
    )


LIBRARY_CATALOG_COUNT_TTL = 120  # seconds; catalog totals change slowly


def _cached_catalog_count(qs: QuerySet, cache_key: str | None) -> int:
    """
    COUNT(*) over the approved catalog, memoised in the shared cache.

    These totals are identical for every viewer and only move when a clip is
    approved or removed, yet they were recomputed on every Library request —
    two full scans per page view. `cache_key` is None for free-text searches
    (unbounded key space); those are served by the pg_trgm indexes instead.
    """
    if cache_key is None:
        return qs.count()
    cached = cache.get(cache_key)
    if cached is not None:
        return int(cached)
    value = qs.count()
    cache.set(cache_key, value, timeout=LIBRARY_CATALOG_COUNT_TTL)
    return value


LIBRARY_PAGE_SIZE = 6
LIBRARY_POPULAR_ROW_LIMIT = 6

# Watch queue: one clip is on screen at a time, so a window of 12 buffers
# several swipes ahead without serializing the whole catalogue per request.
LIBRARY_WATCH_PAGE_SIZE = 12
LIBRARY_WATCH_MAX_PAGE_SIZE = 30
LIBRARY_WATCH_FOCUS_LEAD_IN = 2
LIBRARY_BROWSE_CAP = 30  # Mindful cap (5 pages of 6) when casually browsing unfiltered
LIBRARY_SEARCH_CAP = 60  # Deeper cap (10 pages of 6) when searching or filtering by topic


@library_router.get("", response=LibraryResponseSchema)
@library_router.get("/", response=LibraryResponseSchema)
@rate_limit("library_read", limit=120, window_seconds=60)
def list_library_content(
    request,
    q: str = "",
    topic: str = "all",
    sort_by: str = "recent",
    limit: int = LIBRARY_PAGE_SIZE,
    offset: int = 0,
    refresh_seed: int | None = None,
):
    """
    Returns curated 'Popular this week' clips (on page 0) and 6-by-6 paginated
    'Explore Clips' bounded by a mindful browse cap (30 clips unfiltered; 60 clips
    when searching or filtering by a specific topic) so the Library stays fast
    and never degrades into an endless 10,000-clip doomscroll.
    """
    import hashlib

    safe_limit = max(1, min(int(limit), 30))
    safe_offset = max(0, int(offset))
    clean_q = q.strip()
    clean_topic = (topic or "all").strip().lower()
    is_targeted_lookup = bool(clean_q) or clean_topic != "all"
    browse_cap = LIBRARY_SEARCH_CAP if is_targeted_lookup else LIBRARY_BROWSE_CAP

    user = get_optional_user(request)
    saved_clip_ids: set[str] = set()
    if user:
        if safe_offset == 0:
            from apps.feed.ranking import record_user_search_signal

            record_user_search_signal(user, query=clean_q, topic_filter=clean_topic)
        # Saved flags are hydrated after the page is chosen, scoped to it.

    base_approved = Clip.objects.filter(
        verification_status=Clip.VerificationStatus.APPROVED
    ).select_related("creator")

    # 1. Popular This Week row (only queried on offset == 0 to keep subsequent 6-by-6 pages instant)
    if safe_offset == 0:
        popular_base = _apply_library_filters_and_sort(
            base_approved.filter(is_popular_this_week=True),
            q=clean_q,
            filter_key=clean_topic,
            sort_by=sort_by if sort_by != "recent" else "popular",
        )
        total_popular_count = _cached_catalog_count(
            popular_base,
            None if clean_q else f"lib:count:popular:{clean_topic}:{sort_by}",
        )
        popular_qs = list(popular_base[:LIBRARY_POPULAR_ROW_LIMIT])
    else:
        total_popular_count = 0
        popular_qs = []

    # 2. Explore Short Clips query (6-by-6 paginated within the mindful browse window)
    explore_base = _apply_library_filters_and_sort(
        base_approved,
        q=clean_q,
        filter_key=clean_topic,
        sort_by=sort_by,
    )
    total_explore_count = _cached_catalog_count(
        explore_base,
        None if clean_q else f"lib:count:explore:{clean_topic}:{sort_by}",
    )
    window_total = min(total_explore_count, browse_cap)

    if safe_offset >= window_total:
        explore_qs = []
    elif refresh_seed is not None and not clean_q:
        # Deterministic rotation when user asks to refresh for a fresh set of curated clips
        pool_ids = list(
            explore_base.values_list("id", flat=True)[: max(browse_cap * 4, 120)]
        )
        pool_ids.sort(
            key=lambda cid: hashlib.sha256(
                f"lib:{refresh_seed}:{cid}".encode("utf-8")
            ).hexdigest()
        )
        page_ids = pool_ids[safe_offset : min(safe_offset + safe_limit, window_total)]
        clips_by_id = {c.id: c for c in base_approved.filter(id__in=page_ids)}
        explore_qs = [clips_by_id[cid] for cid in page_ids if cid in clips_by_id]
    else:
        slice_end = min(safe_offset + safe_limit, window_total)
        explore_qs = list(explore_base[safe_offset:slice_end])

    # Hydrate "saved" flags for the clips on this page only, so the cost stays
    # O(page size) instead of growing with the viewer's whole saved library.
    if user:
        page_clip_ids = [c.id for c in popular_qs] + [c.id for c in explore_qs]
        if page_clip_ids:
            saved_clip_ids = {
                str(cid)
                for cid in SavedClip.objects.filter(
                    user=user, clip_id__in=page_clip_ids
                ).values_list("clip_id", flat=True)
            }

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
            speaker_citation="",
            duration=_format_duration_mmss(c.duration_seconds),
            duration_seconds=c.duration_seconds,
            views=_format_compact_views(c.views_count),
            views_count=c.views_count,
            saves_count=c.saves_count,
            image_url=resolve_cdn_thumbnail_url(c.resolved_thumbnail_url, c.resolved_poster_url),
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
            speaker_citation="",
            duration=_format_duration_mmss(c.duration_seconds),
            duration_seconds=c.duration_seconds,
            views=_format_compact_views(c.views_count),
            views_count=c.views_count,
            saves_count=c.saves_count,
            alt=f"{c.title} uploaded by {c.creator.full_name if c.creator else c.scholar_name}",
            image_url=resolve_cdn_thumbnail_url(c.resolved_thumbnail_url, c.resolved_poster_url),
            video_url=resolve_cdn_video_url(c.resolved_video_url, request=request),
            is_saved=str(c.id) in saved_clip_ids,
            created_at_iso=c.created_at.isoformat(),
        )
        for c in explore_qs
    ]

    next_offset = safe_offset + len(explore_items)
    has_more = next_offset < window_total and len(explore_items) > 0
    capped_for_mindful_browse = (not has_more) and (total_explore_count > window_total)

    return LibraryResponseSchema(
        query=clean_q,
        active_filter=clean_topic,
        sort_by=sort_by,
        total_popular_count=total_popular_count,
        total_explore_count=total_explore_count,
        curated_and_verified=True,
        popular_clips=popular_items,
        explore_clips=explore_items,
        has_more=has_more,
        next_offset=next_offset if has_more else None,
        browse_cap=browse_cap,
        capped_for_mindful_browse=capped_for_mindful_browse,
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


def _popular_week_category_from_parts(
    title: str, filter_key: str, category_label: str
) -> str:
    """
    Category resolution from the three columns it actually reads, so callers can
    classify from a cheap `values_list` projection instead of hydrating Clip rows.
    """
    key = (filter_key or "").lower()
    cat = (category_label or "").lower()
    name = (title or "").lower()
    if key in ("duas", "adhkar") or "adhkar" in cat or "dua" in cat:
        return "adhkar"
    if key in ("quran", "tafsir") or "tafsir" in cat or "quran" in cat or "surah" in name:
        return "tafsir"
    if key in ("family", "seerah") or "family" in cat or "home" in name:
        return "family"
    return "heart"


def _resolve_popular_week_category(clip: Clip) -> str:
    return _popular_week_category_from_parts(
        clip.title, clip.filter_key, clip.category_label
    )


@library_router.get("/popular", response=PopularThisWeekResponseSchema)
@library_router.get("/popular/", response=PopularThisWeekResponseSchema)
@rate_limit("library_popular_read", limit=120, window_seconds=60)
def list_popular_this_week(
    request,
    category: str = "all",
    sort_by: str = "most_saved",
    q: str = "",
    limit: int = LIBRARY_PAGE_SIZE,
    offset: int = 0,
):
    """
    Returns the dedicated 'Popular This Week' 2-column catalog screen (/library/popular),
    paginated 6-by-6 (capped at 30 curated popular clips) with category filters and sort toggle.
    """
    safe_limit = max(1, min(int(limit), 30))
    safe_offset = max(0, int(offset))

    user = get_optional_user(request)
    saved_clip_ids: set[str] = set()
    if user:
        if safe_offset == 0:
            from apps.feed.ranking import record_user_search_signal

            record_user_search_signal(user, query=q, topic_filter=category)
        # Saved flags are hydrated after the page is chosen, scoped to it.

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

    all_popular = list(qs[: LIBRARY_BROWSE_CAP * 2])
    top_saved_clip_id: str | None = None
    if all_popular:
        most_saved_clip = max(all_popular, key=lambda c: (c.saves_count, c.views_count))
        top_saved_clip_id = str(most_saved_clip.id)

    clean_cat = category.strip().lower() or "all"
    matching_clips: list[tuple[Clip, str]] = []
    for clip in all_popular:
        resolved_cat = _resolve_popular_week_category(clip)
        if clean_cat != "all" and resolved_cat != clean_cat:
            continue
        matching_clips.append((clip, resolved_cat))

    total_matching = min(len(matching_clips), LIBRARY_BROWSE_CAP)
    page_slice = matching_clips[safe_offset : min(safe_offset + safe_limit, total_matching)]

    # Hydrate "saved" flags for this page only (O(page size), not O(saved library)).
    if user and page_slice:
        saved_clip_ids = {
            str(cid)
            for cid in SavedClip.objects.filter(
                user=user, clip_id__in=[c.id for c, _ in page_slice]
            ).values_list("clip_id", flat=True)
        }

    serialized_clips: list[PopularThisWeekClipSchema] = []
    for clip, resolved_cat in page_slice:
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
                speaker_citation="",
                duration=_format_duration_mmss(clip.duration_seconds),
                duration_seconds=clip.duration_seconds,
                views=f"{_format_compact_views(clip.views_count)} views",
                views_count=clip.views_count,
                saves_count=clip.saves_count,
                image_url=resolve_cdn_thumbnail_url(clip.resolved_thumbnail_url, clip.resolved_poster_url),
                video_url=resolve_cdn_video_url(clip.resolved_video_url, request=request),
                is_saved=str(clip.id) in saved_clip_ids,
                created_at_iso=clip.created_at.isoformat(),
            )
        )

    next_offset = safe_offset + len(serialized_clips)
    has_more = next_offset < total_matching and len(serialized_clips) > 0

    return PopularThisWeekResponseSchema(
        category=clean_cat,
        sort_by=clean_sort,
        total_count=total_matching,
        period_label="Past 7 Days",
        verified_authentic=True,
        clips=serialized_clips,
        has_more=has_more,
        next_offset=next_offset if has_more else None,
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
    cursor: int = 0,
    limit: int = LIBRARY_WATCH_PAGE_SIZE,
):
    """
    Public/Optional-Auth Endpoint: Returns the topic/search/popular Library queue as playable `FeedClipSchema`
    items for `/library/watch`. 100% exempt from `DailyWatchSession` ("Bookshelf Mode") so intentional study
    in `/library` and `/library/popular` plays freely without counting toward or getting cut off by daily feed limits.

    Paginated: a window of clips is hydrated per request rather than the whole
    matching catalogue.
    """
    user = get_optional_user(request)
    clean_focus = focus_clip_id.strip()
    clean_source = source.strip().lower() or "explore"
    clean_topic = topic.strip().lower() or "all"
    clean_cat = category.strip().lower() or "all"
    clean_sort = sort_by.strip().lower() or "recent"
    clean_q = q.strip()
    max_cap = getattr(settings, "BARAKAH_MAX_CLIP_DURATION_SECONDS", 180)

    liked_clip_ids: set[str] = set()
    saved_clip_ids: set[str] = set()
    reshared_clip_ids: set[str] = set()
    followed_creator_ids: set = set()

    # Interaction flags are hydrated after `candidate_clips` is built, scoped to it.

    base_approved = (
        Clip.objects.filter(verification_status=Clip.VerificationStatus.APPROVED)
        .filter(~Q(video_url="") | ~Q(poster_url=""))
        .select_related("creator")
        .prefetch_related("media_assets")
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
        queue_qs = pop_qs
        popular_category_filter = clean_cat
    elif clean_source == "popular_row":
        back_href = "/library"
        topic_label = LIBRARY_TOPIC_LABELS.get(clean_topic, "Library")
        context_title = (
            f"Popular • {topic_label}" if clean_topic != "all" else "Popular this week"
        )
        queue_qs = _apply_library_filters_and_sort(
            base_approved.filter(is_popular_this_week=True),
            q=clean_q,
            filter_key=clean_topic,
            sort_by="popular",
        )
        popular_category_filter = "all"
    else:
        back_href = "/library"
        if clean_q:
            context_title = f'Search: "{clean_q}"'
        else:
            context_title = LIBRARY_TOPIC_LABELS.get(clean_topic, "Library")
        queue_qs = _apply_library_filters_and_sort(
            base_approved,
            q=clean_q,
            filter_key=clean_topic,
            sort_by=clean_sort,
        )
        popular_category_filter = "all"

    # Read ONLY the ordering/classifying columns, never whole rows. This used to
    # materialise the entire approved catalogue (media assets prefetched) on
    # every open of the watch player.
    id_rows = list(
        queue_qs.values_list("id", "title", "filter_key", "category_label")
    )
    if popular_category_filter != "all":
        id_rows = [
            row
            for row in id_rows
            if _popular_week_category_from_parts(row[1], row[2], row[3])
            == popular_category_filter
        ]
    ordered_ids = [row[0] for row in id_rows]

    # Ensure `focus_clip_id` is always included even if filters changed
    focus_uuid = parse_uuid_or_none(clean_focus) if clean_focus else None
    if focus_uuid and focus_uuid not in ordered_ids:
        if base_approved.filter(id=focus_uuid).exists():
            ordered_ids = [focus_uuid] + ordered_ids

    total_count = len(ordered_ids)

    # Window on the focused clip so deep links land without shipping the queue.
    safe_limit = max(1, min(int(limit), LIBRARY_WATCH_MAX_PAGE_SIZE))
    if cursor:
        start_idx = max(0, min(int(cursor), total_count))
    elif focus_uuid and focus_uuid in ordered_ids:
        start_idx = max(0, ordered_ids.index(focus_uuid) - LIBRARY_WATCH_FOCUS_LEAD_IN)
    else:
        start_idx = 0
    end_idx = min(start_idx + safe_limit, total_count)
    window_ids = ordered_ids[start_idx:end_idx]

    clip_by_id = {c.id: c for c in base_approved.filter(id__in=window_ids)}
    candidate_clips = [clip_by_id[cid] for cid in window_ids if cid in clip_by_id]

    # Hydrate the viewer's interaction flags for the clips actually being served.
    # Scoped by id, these ride the (user, clip) unique indexes and stay O(page size).
    if user and candidate_clips:
        candidate_ids = [c.id for c in candidate_clips]
        liked_clip_ids = {
            str(cid)
            for cid in ClipLike.objects.filter(
                user=user, clip_id__in=candidate_ids
            ).values_list("clip_id", flat=True)
        }
        saved_clip_ids = {
            str(cid)
            for cid in SavedClip.objects.filter(
                user=user, clip_id__in=candidate_ids
            ).values_list("clip_id", flat=True)
        }
        reshared_clip_ids = {
            str(cid)
            for cid in ClipReshare.objects.filter(
                user=user, clip_id__in=candidate_ids
            ).values_list("clip_id", flat=True)
        }
        candidate_creator_ids = {c.creator_id for c in candidate_clips if c.creator_id}
        if candidate_creator_ids:
            followed_creator_ids = set(
                CreatorFollow.objects.filter(
                    follower=user, creator_id__in=candidate_creator_ids
                ).values_list("creator_id", flat=True)
            )

    seen_ids: set[str] = set()
    serialized_clips: list[FeedClipSchema] = []
    for clip in candidate_clips:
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

    # `total_count` is the whole matching queue; `initial_index` is relative to
    # THIS window.
    has_more = end_idx < total_count

    return LibraryWatchResponseSchema(
        source=clean_source,
        context_title=context_title,
        back_href=back_href,
        total_count=total_count,
        initial_index=initial_index,
        cursor=start_idx,
        next_cursor=end_idx if has_more else None,
        has_more=has_more,
        clips=serialized_clips,
    )
