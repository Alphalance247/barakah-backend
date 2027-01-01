"""
Moderation Review Queue & Private Quarantine Media Preview APIs (/api/v1/moderation/).
All review endpoints require staff or MODERATOR role.
"""
from datetime import timedelta
from pathlib import Path
import re

from django.db.models import Q
from django.http import Http404, HttpRequest, HttpResponse, StreamingHttpResponse
from django.utils import timezone
from ninja import Router

from apps.accounts.api import StructuredAPIError
from apps.accounts.auth import get_optional_user, require_authenticated_user
from apps.accounts.models import User
from apps.common.ratelimit import rate_limit
from apps.common.validators import SAFE_CONTENT_TYPES, parse_uuid_or_none
from apps.content.models import Clip, ClipUploadAttachment, UploadedMedia
from apps.moderation.feedback import (
    PRESET_REVIEWER_NOTES,
    REASON_FIX_TEXT,
    REASON_HEADLINES,
    VALID_REASON_CODES,
    VALID_REJECTION_PARTS,
)
from apps.moderation.models import Appeal, ClipReport, ModerationRun, ReviewTask
from apps.moderation.schemas import ReviewDecisionInput
from apps.moderation.services import (
    confirm_rejection,
    get_media_preview_url,
    get_quarantine_storage,
    overturn_rejection,
    MediaUnavailable,
    publish,
    read_quarantine_bytes,
    reject,
    remove,
    verify_quarantine_preview_token,
)
from apps.moderation.trust import get_active_strikes_count

moderation_router = Router()

RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")
CLAIM_TTL_MINUTES = 10
MAX_RANGE_BYTES = 2 * 1024 * 1024  # a smaller 206 than asked for is valid


def _require_reviewer(request: HttpRequest) -> User:
    user = require_authenticated_user(request)
    if not (user.is_staff or user.is_superuser or user.role == User.Role.MODERATOR):
        raise StructuredAPIError(
            status_code=403,
            code="REVIEWER_REQUIRED",
            message="You do not have permission to access the moderation review queue.",
        )
    return user


@moderation_router.get("/quarantine-preview/{media_id}")
def stream_quarantine_preview(request: HttpRequest, media_id: str, token: str = ""):
    """
    Serves a quarantined file ONLY to the owning uploader or a staff reviewer via a short-lived
    signed token (5 minutes) or authenticated staff/owner session, supporting HTTP 206 seeking.
    """
    media_uuid = parse_uuid_or_none(media_id)
    if media_uuid is None:
        raise Http404("Media not found.")

    upload = UploadedMedia.objects.filter(id=media_uuid).first()
    if not upload:
        raise Http404("Media not found.")

    authorized = False
    if token:
        payload = verify_quarantine_preview_token(token, max_age=300)
        if payload and payload.get("mid") == str(upload.id):
            authorized = True
    if not authorized:
        user = get_optional_user(request)
        if user and (
            user.id == upload.owner_id
            or user.is_staff
            or user.is_superuser
            or user.role == User.Role.MODERATOR
        ):
            authorized = True

    if not authorized:
        raise Http404("Preview link expired or unauthorized.")

    # Never serve the stored client-supplied type: it would let an upload run as HTML here
    content_type = SAFE_CONTENT_TYPES.get(
        Path(upload.storage_key).suffix.lower(), "application/octet-stream"
    )
    storage = get_quarantine_storage()
    try:
        total_size = storage.size(upload.storage_key)
        range_header = request.headers.get("Range", "").strip()
        m = RANGE_RE.match(range_header) if range_header else None

        if m and total_size > 0:
            start = int(m.group(1)) if m.group(1) else 0
            end = int(m.group(2)) if m.group(2) else total_size - 1
            end = min(end, total_size - 1, start + MAX_RANGE_BYTES - 1)
            if start >= total_size or start > end:
                resp = HttpResponse(status=416)
                resp["Content-Range"] = f"bytes */{total_size}"
                return resp
            with storage.open(upload.storage_key, "rb") as fh:
                fh.seek(start)
                chunk = fh.read(end - start + 1)
            resp = HttpResponse(chunk, status=206, content_type=content_type)
            resp["Content-Range"] = f"bytes {start}-{end}/{total_size}"
        else:
            chunk = read_quarantine_bytes(upload.storage_key)
            resp = HttpResponse(chunk, status=200, content_type=content_type)
    except Exception:
        raise Http404("Quarantined media file is no longer available.")

    resp["Content-Length"] = str(len(chunk))
    resp["Accept-Ranges"] = "bytes"
    resp["Cache-Control"] = "private, no-store"
    resp["X-Content-Type-Options"] = "nosniff"
    resp["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return resp


def _serialize_review_task(task: ReviewTask, reviewer: User, request: HttpRequest) -> dict:
    clip = task.clip
    attachments = list(
        ClipUploadAttachment.objects.filter(clip=clip)
        .select_related("media")
        .order_by("order_index", "created_at")
    )
    media_items = [
        {
            "id": str(att.media.id),
            "media_type": att.media.media_type,
            "preview_url": get_media_preview_url(
                att.media, viewer_user_id=str(reviewer.id), request=request
            ),
            "duration_ms": att.media.duration_ms,
        }
        for att in attachments
    ]

    # Fallback if clip was created outside UploadedMedia (legacy/admin clip)
    if not media_items and clip.resolved_video_url:
        media_items.append(
            {
                "id": str(clip.id),
                "media_type": "video",
                "preview_url": clip.resolved_video_url,
                "duration_ms": (clip.duration_seconds or 0) * 1000,
            }
        )

    latest_run = (
        ModerationRun.objects.filter(clip=clip).order_by("-created_at").first()
    )
    open_reports = list(
        ClipReport.objects.filter(clip=clip, status=ClipReport.Status.OPEN)
        .values("category", "note", "weight")[:10]
    )
    appeal_obj = Appeal.objects.filter(clip=clip).first()

    return {
        "id": str(task.id),
        "kind": task.kind,
        "priority": task.priority,
        "status": task.status,
        "claimed_by": task.claimed_by.username if task.claimed_by else None,
        "claimed_at": task.claimed_at.isoformat() if task.claimed_at else None,
        "created_at": task.created_at.isoformat(),
        "proposed": {
            "code": task.proposed_code,
            "part": task.proposed_part,
            "at_ms": task.proposed_at_ms,
            "media_index": task.proposed_media_index,
            "strike_recommended": task.strike_recommended,
        },
        "reviewer_note": task.reviewer_note,
        "clip": {
            "id": str(clip.id),
            "title": clip.title,
            "caption": clip.caption,
            "format": clip.format,
            "status": clip.verification_status,
            "topics": clip.topic_tags if isinstance(clip.topic_tags, list) else [],
            "duration_seconds": clip.duration_seconds,
            "media": media_items,
            "created_at": clip.created_at.isoformat(),
        },
        "uploader": {
            "username": clip.creator.username if clip.creator else "",
            "trust_level": clip.creator.trust_level if clip.creator else "NEW",
            "approved_uploads": clip.creator.approved_uploads if clip.creator else 0,
            "active_strikes": get_active_strikes_count(clip.creator) if clip.creator else 0,
        },
        "ai": {
            "model": latest_run.ai_model if latest_run else "",
            "escalated": latest_run.escalated if latest_run else False,
            "scores": latest_run.ai_raw if latest_run else {},
            "stage_results": latest_run.stage_results if latest_run else {},
        },
        "reports": [
            {
                "category": r["category"],
                "note": r["note"],
                "weight": float(r["weight"]),
            }
            for r in open_reports
        ],
        "appeal_message": appeal_obj.message if appeal_obj else "",
    }


@moderation_router.get("/review/tasks")
@rate_limit("moderation_review_list", limit=120, window_seconds=60)
def list_review_tasks(request: HttpRequest, kind: str = "all", limit: int = 25):
    """Staff/Moderator Endpoint: Returns priority-ordered pending review tasks (§12)."""
    reviewer = _require_reviewer(request)
    safe_limit = max(1, min(int(limit), 50))
    now = timezone.now()
    stale_claim_cutoff = now - timedelta(minutes=CLAIM_TTL_MINUTES)

    # Release expired claims automatically
    ReviewTask.objects.filter(
        status=ReviewTask.Status.CLAIMED,
        claimed_at__lt=stale_claim_cutoff,
    ).update(status=ReviewTask.Status.OPEN, claimed_by=None, claimed_at=None)

    qs = (
        ReviewTask.objects.filter(
            status__in=(ReviewTask.Status.OPEN, ReviewTask.Status.CLAIMED)
        )
        .exclude(excluded_reviewer=reviewer)
        .filter(Q(claimed_by__isnull=True) | Q(claimed_by=reviewer))
        .select_related("clip", "clip__creator", "claimed_by")
        .order_by("-priority", "created_at")
    )
    clean_kind = kind.strip().upper()
    if clean_kind and clean_kind != "ALL":
        qs = qs.filter(kind=clean_kind)

    tasks = list(qs[:safe_limit])
    return {
        "status": "ok",
        "total_open": qs.count(),
        "reason_codes": [
            {
                "code": code,
                "headline": REASON_HEADLINES[code],
                "fix": REASON_FIX_TEXT[code],
                "presets": PRESET_REVIEWER_NOTES.get(code, []),
            }
            for code in sorted(VALID_REASON_CODES)
            if code != "TECHNICAL"
        ],
        "tasks": [_serialize_review_task(t, reviewer, request) for t in tasks],
    }


@moderation_router.post("/review/tasks/{task_id}/claim")
@rate_limit("moderation_review_claim", limit=60, window_seconds=60)
def claim_review_task(request: HttpRequest, task_id: str):
    """Claims a review task for 10 minutes so two reviewers never decide the same clip."""
    reviewer = _require_reviewer(request)
    task_uuid = parse_uuid_or_none(task_id)
    if task_uuid is None:
        raise StructuredAPIError(status_code=404, code="TASK_NOT_FOUND", message="Review task not found.")

    task = ReviewTask.objects.select_related("clip").filter(id=task_uuid).first()
    if not task or task.status == ReviewTask.Status.DONE:
        raise StructuredAPIError(status_code=404, code="TASK_NOT_FOUND", message="Review task is no longer open.")

    if task.excluded_reviewer_id == reviewer.id:
        raise StructuredAPIError(
            status_code=403,
            code="APPEAL_REQUIRES_DIFFERENT_REVIEWER",
            message="Second reviews (appeals) must be handled by a different reviewer.",
        )

    now = timezone.now()
    if (
        task.status == ReviewTask.Status.CLAIMED
        and task.claimed_by_id != reviewer.id
        and task.claimed_at
        and task.claimed_at >= now - timedelta(minutes=CLAIM_TTL_MINUTES)
    ):
        raise StructuredAPIError(
            status_code=409,
            code="TASK_ALREADY_CLAIMED",
            message="This item is currently being reviewed by another moderator.",
        )

    task.status = ReviewTask.Status.CLAIMED
    task.claimed_by = reviewer
    task.claimed_at = now
    task.save(update_fields=["status", "claimed_by", "claimed_at", "updated_at"])
    return {
        "status": "claimed",
        "task_id": str(task.id),
        "claimed_by": reviewer.username,
    }


@moderation_router.post("/review/tasks/{task_id}/decide")
@rate_limit("moderation_review_decide", limit=60, window_seconds=60)
def decide_review_task(
    request: HttpRequest,
    task_id: str,
    payload: ReviewDecisionInput,
):
    """
    Human reviewer final decision endpoint (R-1 & R-3):
    - `confirm_rejection` / `reject` / `remove`: requires a valid `reason_code` and `part`.
    - `overturn_rejection` / `approve`: publishes the clip (and revokes strikes on overturned appeals).
    - `dismiss_report`: restores a hidden clip and marks open reports dismissed.
    """
    reviewer = _require_reviewer(request)
    task_uuid = parse_uuid_or_none(task_id)
    if task_uuid is None:
        raise StructuredAPIError(status_code=404, code="TASK_NOT_FOUND", message="Review task not found.")

    task = (
        ReviewTask.objects.select_related("clip", "clip__creator")
        .filter(id=task_uuid)
        .first()
    )
    if not task or task.status == ReviewTask.Status.DONE:
        raise StructuredAPIError(status_code=404, code="TASK_NOT_FOUND", message="Review task is already completed.")

    if task.excluded_reviewer_id == reviewer.id:
        raise StructuredAPIError(
            status_code=403,
            code="APPEAL_REQUIRES_DIFFERENT_REVIEWER",
            message="Second reviews (appeals) must be handled by a different reviewer.",
        )

    action = payload.action
    now = timezone.now()

    # A leftover task must not reverse a final decision. Only an appeal reopens one.
    final_statuses = (Clip.VerificationStatus.REJECTED, Clip.VerificationStatus.REMOVED)
    if task.kind != ReviewTask.Kind.APPEAL and task.clip.verification_status in final_statuses:
        ReviewTask.objects.filter(id=task.id).update(
            status=ReviewTask.Status.DONE, decision="SUPERSEDED", done_at=now
        )
        raise StructuredAPIError(
            status_code=409,
            code="CLIP_ALREADY_DECIDED",
            message="A final decision has already been made on this item.",
        )

    if action in ("confirm_rejection", "reject", "remove"):
        code = (payload.reason_code or task.proposed_code or "").strip().upper()
        part = (payload.part or task.proposed_part or "").strip().upper()
        if code not in VALID_REASON_CODES or code == "TECHNICAL":
            raise StructuredAPIError(
                status_code=400,
                code="REASON_CODE_REQUIRED",
                message="Please select a valid policy reason before rejecting.",
                field_errors={"reason_code": "Select a guideline reason."},
            )
        if part not in VALID_REJECTION_PARTS:
            part = "IMAGE" if task.clip.format == Clip.FormatChoices.POST else "VISUALS"

        at_ms = payload.at_ms if payload.at_ms is not None else task.proposed_at_ms
        media_idx = (
            payload.media_index
            if payload.media_index is not None
            else task.proposed_media_index
        )

        if action == "confirm_rejection":
            clip = confirm_rejection(
                task,
                by=reviewer,
                code=code,
                part=part,
                at_ms=at_ms,
                media_index=media_idx,
                user_note=payload.user_note,
                strike=payload.strike,
                reviewer_note=payload.reviewer_note,
            )
        elif action == "remove":
            clip = remove(
                task.clip,
                by=reviewer,
                code=code,
                part=part,
                at_ms=at_ms,
                media_index=media_idx,
                user_note=payload.user_note,
                strike=payload.strike,
                task=task,
                reviewer_note=payload.reviewer_note,
            )
        else:
            clip = reject(
                task.clip,
                by=reviewer,
                code=code,
                part=part,
                at_ms=at_ms,
                media_index=media_idx,
                user_note=payload.user_note,
                strike=payload.strike,
                task=task,
                reviewer_note=payload.reviewer_note,
            )
        return {
            "status": "decided",
            "task_id": str(task.id),
            "clip_id": str(clip.id),
            "clip_status": clip.verification_status,
        }

    if action == "overturn_rejection":
        try:
            clip = overturn_rejection(task, by=reviewer, reviewer_note=payload.reviewer_note)
        except MediaUnavailable:
            raise StructuredAPIError(
                status_code=409,
                code="MEDIA_UNAVAILABLE",
                message="The file for this item is no longer stored, so it cannot be published.",
            )
        return {
            "status": "decided",
            "task_id": str(task.id),
            "clip_id": str(clip.id),
            "clip_status": clip.verification_status,
        }

    if action == "dismiss_report":
        ClipReport.objects.filter(
            clip=task.clip, status=ClipReport.Status.OPEN
        ).update(status=ClipReport.Status.DISMISSED)
        clip = publish(
            task.clip,
            by=f"reviewer:{reviewer.id}",
            reopen=task.kind == ReviewTask.Kind.APPEAL,
        )
        task.status = ReviewTask.Status.DONE
        task.claimed_by = reviewer
        task.decision = "DISMISSED_REPORT"
        task.reviewer_note = payload.reviewer_note
        task.done_at = now
        task.save(
            update_fields=[
                "status",
                "claimed_by",
                "decision",
                "reviewer_note",
                "done_at",
                "updated_at",
            ]
        )
        return {
            "status": "decided",
            "task_id": str(task.id),
            "clip_id": str(clip.id),
            "clip_status": clip.verification_status,
        }

    # action == "approve"
    clip = publish(
        task.clip,
        by=f"reviewer:{reviewer.id}",
        reopen=task.kind == ReviewTask.Kind.APPEAL,
    )
    task.status = ReviewTask.Status.DONE
    task.claimed_by = reviewer
    task.decision = "APPROVED"
    task.reviewer_note = payload.reviewer_note
    task.done_at = now
    task.save(
        update_fields=[
            "status",
            "claimed_by",
            "decision",
            "reviewer_note",
            "done_at",
            "updated_at",
        ]
    )
    return {
        "status": "decided",
        "task_id": str(task.id),
        "clip_id": str(clip.id),
        "clip_status": clip.verification_status,
    }
