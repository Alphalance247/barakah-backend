"""
Single authoritative status-transition & quarantine-storage service for Barakah moderation (§10.1).

CRITICAL PRODUCT INVARIANT (R-1):
- The automated pipeline may ONLY call `publish()`, `propose_rejection()`, `send_to_review()`,
  `mark_technical_error()`, or `set_step()`.
- ONLY human reviewer actions (`confirm_rejection()`, `reject()`, `remove()`) may set
  `Clip.VerificationStatus.REJECTED` or issue a `Strike`.
"""
from datetime import timedelta
import logging
import os
from pathlib import Path
from typing import Literal
import uuid

from django.conf import settings
from django.core import signing
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage, storages
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.accounts.models import User
from apps.content.media_cleanup import take_down_public_media
from apps.content.models import Clip, ClipMediaAsset, ClipUploadAttachment, UploadedMedia
from apps.moderation.appeals import NON_APPEALABLE_CODES, has_purged_media
from apps.moderation.decision import Decision
from apps.moderation.feedback import REASON_HEADLINES
from apps.moderation.models import (
    Appeal,
    ClipReport,
    FingerprintDecision,
    ReviewTask,
    Strike,
)
from apps.moderation.trust import refresh_user_trust_level, should_sample_spot_check
from apps.notifications.services import (
    notify_clip_needs_attention,
    notify_clip_published,
)

logger = logging.getLogger(__name__)

StepKey = Literal[
    "uploading",
    "file_check",
    "safety_check",
    "content_review",
    "finalising",
]

QUARANTINE_SIGNING_SALT = "barakah-quarantine-preview-v1"


def get_quarantine_storage():
    """Returns the private quarantine Django storage backend (never publicly served)."""
    return storages["quarantine"]


def save_to_quarantine(user_id, uploaded_file, canonical_ext: str) -> str:
    """Saves an uploaded file strictly to private quarantine storage (`<user_id>/<uuid><ext>`)."""
    q_storage = get_quarantine_storage()
    rel_key = f"{user_id}/{uuid.uuid4().hex}{canonical_ext}"
    return q_storage.save(rel_key, uploaded_file)


def read_quarantine_bytes(storage_key: str) -> bytes:
    """Reads raw bytes from private quarantine storage."""
    q_storage = get_quarantine_storage()
    with q_storage.open(storage_key, "rb") as fh:
        return fh.read()


def purge_quarantined_media(uploads, *, reason: str = "") -> int:
    """
    Deletes quarantine objects for `uploads` and marks the rows PURGED.

    This is the single place `UploadedMedia.Status.PURGED` is assigned. Before
    it existed the status was declared on the model but never used by any code
    path, so quarantine files for abandoned and rejected uploads were kept
    forever and kept counting against the uploader's daily file ceiling.

    Already-PURGED rows are skipped, so this is safe to re-run. Storage errors
    are logged rather than raised: the row is still marked PURGED, because a
    file we cannot delete is not a reason to keep charging the user for it.
    Returns the number of rows purged.
    """
    uploads = [u for u in uploads if u.status != UploadedMedia.Status.PURGED]
    if not uploads:
        return 0

    q_storage = get_quarantine_storage()
    for upload in uploads:
        if not upload.storage_key:
            continue
        try:
            q_storage.delete(upload.storage_key)
        except Exception:
            logger.warning(
                "Could not remove quarantine object %s while purging (%s)",
                upload.storage_key,
                reason or "no reason given",
            )

    purged = UploadedMedia.objects.filter(id__in=[u.id for u in uploads]).update(
        status=UploadedMedia.Status.PURGED,
        updated_at=timezone.now(),
    )
    if purged:
        logger.info("Purged %s quarantined upload(s) (%s)", purged, reason or "unspecified")
    return purged


def create_quarantine_preview_token(media_id: str, viewer_user_id: str) -> str:
    """Creates a short-lived signed token allowing only the owner or staff to preview quarantined media."""
    return signing.dumps(
        {"mid": str(media_id), "uid": str(viewer_user_id)},
        salt=QUARANTINE_SIGNING_SALT,
    )


def verify_quarantine_preview_token(token: str, max_age: int = 300) -> dict | None:
    try:
        data = signing.loads(token, salt=QUARANTINE_SIGNING_SALT, max_age=max_age)
        if isinstance(data, dict) and data.get("mid"):
            return data
    except Exception:
        return None
    return None


def get_media_preview_url(
    upload: UploadedMedia,
    *,
    viewer_user_id: str,
    request=None,
) -> str:
    """
    Returns a short-lived preview URL for quarantined media (S3 presigned URL if S3 quarantine is
    enabled, otherwise a 5-minute signed private backend stream URL), or the public CDN URL if published.
    """
    if upload.status == UploadedMedia.Status.PUBLISHED and upload.public_key:
        try:
            url = default_storage.url(upload.public_key)
            if url.startswith("/") and request is not None:
                return request.build_absolute_uri(url)
            return url
        except Exception:
            pass

    if getattr(settings, "AWS_S3_QUARANTINE_ENABLED", False):
        try:
            return get_quarantine_storage().url(upload.storage_key)
        except Exception:
            pass

    token = create_quarantine_preview_token(str(upload.id), str(viewer_user_id))
    rel_url = f"/api/v1/moderation/quarantine-preview/{upload.id}?token={token}"
    if request is not None:
        return request.build_absolute_uri(rel_url)
    return rel_url


def set_step(clip: Clip, step: StepKey) -> None:
    """Updates the user-facing verification progress step (R-2) without changing approval status."""
    now = timezone.now()
    Clip.all_objects.filter(id=clip.id).update(
        verification_step=step,
        step_started_at=now,
    )
    clip.verification_step = step
    clip.step_started_at = now


def _upload_quarantined_media_to_public(
    clip: Clip,
) -> tuple[list[tuple[UploadedMedia, int, str]], list[str], str, str]:
    """
    Copies all quarantined attachments for `clip` into public storage OUTSIDE any DB transaction
    so network I/O (S3 upload) never holds a SQLite/Postgres transaction lock.
    Also generates an HD JPEG poster frame AND a lightweight 480px WebP grid thumbnail (~20 KB).
    Returns `(published_entries, quarantine_keys_to_delete, auto_poster_key, auto_thumb_key)`.
    """
    from apps.moderation.media import (
        extract_video_poster_bytes,
        make_webp_thumbnail_bytes,
    )

    now = timezone.now()
    attachments = list(
        ClipUploadAttachment.objects.filter(clip=clip)
        .select_related("media")
        .order_by("order_index", "created_at")
    )

    published_entries: list[tuple[UploadedMedia, int, str]] = []
    quarantine_keys_to_delete: list[str] = []
    has_explicit_image = any(
        att.media.media_type == UploadedMedia.MediaType.IMAGE for att in attachments
    )
    auto_poster_key = ""
    auto_thumb_key = ""

    for idx, att in enumerate(attachments):
        media = att.media
        if media.status == UploadedMedia.Status.PUBLISHED and media.public_key:
            pub_key = media.public_key
        else:
            # Normalized videos are always MP4 (H.264/AAC faststart)
            ext = (
                ".mp4"
                if media.media_type == UploadedMedia.MediaType.VIDEO
                else (Path(media.storage_key).suffix or ".jpg")
            )
            folder = "videos" if media.media_type == UploadedMedia.MediaType.VIDEO else "posters"
            target_path = f"{folder}/{now.year}/{now.month:02d}/{uuid.uuid4().hex}{ext}"

            raw_bytes = read_quarantine_bytes(media.storage_key)
            pub_key = ""
            last_exc: Exception | None = None
            for attempt in range(3):
                try:
                    pub_key = default_storage.save(target_path, ContentFile(raw_bytes))
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    if attempt < 2:
                        import time

                        logger.warning(
                            "Public storage upload attempt %d failed for %s (%s); retrying...",
                            attempt + 1,
                            media.id,
                            exc,
                        )
                        time.sleep(2.0 * (attempt + 1))
            if last_exc is not None:
                raise last_exc
            quarantine_keys_to_delete.append(media.storage_key)

            # Generate lightweight 480px WebP thumbnail for photo posts
            if (
                media.media_type == UploadedMedia.MediaType.IMAGE
                and not auto_thumb_key
                and not (clip.thumbnail_url or "").strip()
            ):
                try:
                    thumb_bytes = make_webp_thumbnail_bytes(raw_bytes)
                    if thumb_bytes:
                        thumb_target = (
                            f"thumbs/{now.year}/{now.month:02d}/{uuid.uuid4().hex}.webp"
                        )
                        auto_thumb_key = default_storage.save(
                            thumb_target, ContentFile(thumb_bytes)
                        )
                except Exception:
                    logger.warning("WebP thumbnail creation failed for image clip %s", clip.id)

            # Auto-extract and publish a crisp HD JPEG poster + 480px WebP grid thumbnail for video uploads
            if (
                media.media_type == UploadedMedia.MediaType.VIDEO
                and not has_explicit_image
                and not auto_poster_key
                and not (clip.poster_url or "").strip()
            ):
                try:
                    poster_bytes = extract_video_poster_bytes(
                        raw_bytes,
                        suffix=ext,
                        duration_ms=media.duration_ms,
                    )
                    if poster_bytes:
                        poster_target = (
                            f"posters/{now.year}/{now.month:02d}/{uuid.uuid4().hex}.jpg"
                        )
                        auto_poster_key = default_storage.save(
                            poster_target, ContentFile(poster_bytes)
                        )
                        thumb_bytes = make_webp_thumbnail_bytes(poster_bytes)
                        if thumb_bytes and not auto_thumb_key:
                            thumb_target = (
                                f"thumbs/{now.year}/{now.month:02d}/{uuid.uuid4().hex}.webp"
                            )
                            auto_thumb_key = default_storage.save(
                                thumb_target, ContentFile(thumb_bytes)
                            )
                except Exception:
                    logger.warning(
                        "Auto poster extraction/upload failed for clip %s; continuing without poster",
                        clip.id,
                        exc_info=True,
                    )

        published_entries.append((media, idx, pub_key))

    return (
        published_entries,
        quarantine_keys_to_delete,
        auto_poster_key,
        auto_thumb_key,
    )


def _record_published_media_in_db(
    clip: Clip,
    published_entries: list[tuple[UploadedMedia, int, str]],
    *,
    auto_poster_key: str = "",
    auto_thumb_key: str = "",
) -> None:
    """Fast, pure-DB persistence of already-uploaded public keys inside `publish()` transaction."""
    first_video_key = ""
    first_image_key = ""

    for media, idx, pub_key in published_entries:
        if media.status != UploadedMedia.Status.PUBLISHED or media.public_key != pub_key:
            media.public_key = pub_key
            media.status = UploadedMedia.Status.PUBLISHED
            media.save(update_fields=["public_key", "status", "updated_at"])

        if media.media_type == UploadedMedia.MediaType.VIDEO and not first_video_key:
            first_video_key = pub_key
        elif media.media_type == UploadedMedia.MediaType.IMAGE and not first_image_key:
            first_image_key = pub_key

        # Mirror into ClipMediaAsset for multi-image carousels / admin inspection
        asset_type = (
            ClipMediaAsset.MediaType.VIDEO
            if media.media_type == UploadedMedia.MediaType.VIDEO
            else ClipMediaAsset.MediaType.IMAGE
        )
        if not ClipMediaAsset.objects.filter(clip=clip, order_index=idx).exists():
            dur_secs = int((media.duration_ms or 0) // 1000)
            ClipMediaAsset.objects.create(
                clip=clip,
                file=pub_key,
                media_type=asset_type,
                duration_formatted=f"{dur_secs // 60:02d}:{dur_secs % 60:02d}",
                order_index=idx,
            )

    if not first_image_key and auto_poster_key:
        first_image_key = auto_poster_key

    update_fields: list[str] = []
    if first_video_key:
        clip.video_file.name = first_video_key
        try:
            clip.video_url = default_storage.url(first_video_key)
        except Exception:
            pass
        update_fields.extend(["video_file", "video_url"])
    if first_image_key:
        clip.poster_image.name = first_image_key
        try:
            clip.poster_url = default_storage.url(first_image_key)
        except Exception:
            pass
        update_fields.extend(["poster_image", "poster_url"])
    if auto_thumb_key:
        try:
            clip.thumbnail_url = default_storage.url(auto_thumb_key)
            update_fields.append("thumbnail_url")
        except Exception:
            pass

    if update_fields:
        Clip.all_objects.filter(id=clip.id).update(
            **{f: getattr(clip, f) for f in update_fields}
        )


class ClipAlreadyDecided(Exception):
    """A reviewer rejected or removed this clip; only an appeal may publish it."""


def _ensure_publishable(status: str, reopen: bool) -> None:
    if not reopen and status in (
        Clip.VerificationStatus.REJECTED,
        Clip.VerificationStatus.REMOVED,
    ):
        raise ClipAlreadyDecided(status)


def publish(clip: Clip, *, by: str = "pipeline", reopen: bool = False) -> Clip:
    """
    Approves and publishes a clip: copies quarantined media to public storage (S3/CloudFront)
    BEFORE opening the DB transaction, then atomically marks APPROVED, caches SHA-256 decisions,
    refreshes uploader trust, cleans up private quarantine copies, and kicks off adaptive HLS packaging.
    """
    from apps.moderation.media import enqueue_hls_packaging

    _ensure_publishable(
        Clip.all_objects.values_list("verification_status", flat=True).get(id=clip.id),
        reopen,
    )

    (
        published_entries,
        quarantine_keys_to_delete,
        auto_poster_key,
        auto_thumb_key,
    ) = _upload_quarantined_media_to_public(clip)

    with transaction.atomic():
        locked = Clip.all_objects.select_for_update().select_related("creator").get(id=clip.id)
        _ensure_publishable(locked.verification_status, reopen)
        was_already_approved = locked.verification_status == Clip.VerificationStatus.APPROVED

        _record_published_media_in_db(
            locked,
            published_entries,
            auto_poster_key=auto_poster_key,
            auto_thumb_key=auto_thumb_key,
        )

        now = timezone.now()
        locked.verification_status = Clip.VerificationStatus.APPROVED
        locked.verification_step = "finalising"
        locked.rejection_code = ""
        locked.rejection_part = ""
        locked.rejection_media_index = None
        locked.rejection_at_ms = None
        locked.rejection_note = ""
        locked.rejection_final = False
        locked.rejection_final_at = None
        locked.rejection_reason = ""
        locked.verified_at = now
        locked.published_at = locked.published_at or now
        locked.save(
            update_fields=[
                "verification_status",
                "verification_step",
                "rejection_code",
                "rejection_part",
                "rejection_media_index",
                "rejection_at_ms",
                "rejection_note",
                "rejection_final",
                "rejection_final_at",
                "rejection_reason",
                "verified_at",
                "published_at",
                "updated_at",
            ]
        )

        # Record SHA-256 approval decision for exact-match reuse on future uploads
        for media, _idx, _pub_key in published_entries:
            if media.sha256:
                FingerprintDecision.objects.update_or_create(
                    sha256=media.sha256,
                    defaults={
                        "decision": FingerprintDecision.Decision.APPROVED,
                        "reason_code": "",
                        "source_clip": locked,
                        "decided_at": now,
                    },
                )

        if not was_already_approved and locked.creator_id:
            User.objects.filter(id=locked.creator_id).update(
                approved_uploads=F("approved_uploads") + 1
            )
            locked.creator.refresh_from_db(fields=["approved_uploads", "trust_level", "date_joined"])
            refresh_user_trust_level(locked.creator)

            # Random post-publish spot check for automated approvals (§6.8)
            if by == "pipeline" and should_sample_spot_check(locked.creator):
                ReviewTask.objects.create(
                    clip=locked,
                    kind=ReviewTask.Kind.SPOT_CHECK,
                    priority=10,
                    status=ReviewTask.Status.OPEN,
                )

        if quarantine_keys_to_delete:
            def _cleanup_quarantine(keys: list[str] = list(quarantine_keys_to_delete)):
                q_storage = get_quarantine_storage()
                for key in keys:
                    try:
                        q_storage.delete(key)
                    except Exception:
                        logger.warning(
                            "Could not remove quarantine object %s after publish", key
                        )

            transaction.on_commit(_cleanup_quarantine)

        has_video = any(
            media.media_type == UploadedMedia.MediaType.VIDEO
            for media, _idx, _key in published_entries
        )
        if has_video and not (locked.hls_manifest_url or "").strip():
            transaction.on_commit(lambda cid=str(locked.id): enqueue_hls_packaging(cid))

        if not was_already_approved:
            published_clip = locked
            transaction.on_commit(
                lambda c=published_clip: notify_clip_published(c)
            )

    logger.info("Clip %s published (by=%s)", clip.id, by)
    return locked


def propose_rejection(
    clip: Clip,
    decision: Decision,
    *,
    is_duplicate_confirmed: bool = False,
) -> ReviewTask:
    """
    Pipeline-ONLY rejection proposal (R-1).
    NEVER sets `REJECTED` and NEVER issues a strike; sets `AUTO_REJECTED` (hidden) and creates
    a human review task pre-filled with the proposed reason, location, and timestamp.
    """
    code = (decision.reason_code or "NOT_ISLAMIC").upper()
    part = (decision.part or ("IMAGE" if clip.format == Clip.FormatChoices.POST else "VISUALS")).upper()
    priority = 20 if is_duplicate_confirmed else 55

    with transaction.atomic():
        locked = Clip.all_objects.select_for_update().get(id=clip.id)
        locked.verification_status = Clip.VerificationStatus.AUTO_REJECTED
        locked.verification_step = "finalising"
        locked.rejection_code = code
        locked.rejection_part = part
        locked.rejection_media_index = decision.media_index
        locked.rejection_at_ms = decision.at_ms
        locked.rejection_final = False
        locked.rejection_reason = REASON_HEADLINES.get(code, "")
        locked.save(
            update_fields=[
                "verification_status",
                "verification_step",
                "rejection_code",
                "rejection_part",
                "rejection_media_index",
                "rejection_at_ms",
                "rejection_final",
                "rejection_reason",
                "updated_at",
            ]
        )

        # Avoid duplicate open AUTO_REJECT tasks on retries
        existing_task = ReviewTask.objects.filter(
            clip=locked,
            kind=ReviewTask.Kind.AUTO_REJECT,
            status__in=(ReviewTask.Status.OPEN, ReviewTask.Status.CLAIMED),
        ).first()
        if existing_task:
            return existing_task

        task = ReviewTask.objects.create(
            clip=locked,
            kind=ReviewTask.Kind.AUTO_REJECT,
            priority=priority,
            status=ReviewTask.Status.OPEN,
            proposed_code=code,
            proposed_part=part,
            proposed_at_ms=decision.at_ms,
            proposed_media_index=decision.media_index,
            strike_recommended=bool(decision.strike_recommended),
            reviewer_note=(
                "Exact SHA-256 match of a previously human-confirmed rejection."
                if is_duplicate_confirmed
                else ""
            ),
        )
        flagged_clip = locked
        transaction.on_commit(
            lambda c=flagged_clip: notify_clip_needs_attention(
                c, is_final_rejection=False
            )
        )
    logger.info("Clip %s moved to AUTO_REJECTED (code=%s, task=%s)", clip.id, code, task.id)
    return task


def send_to_review(
    clip: Clip,
    *,
    kind: str = ReviewTask.Kind.UNCERTAIN,
    priority: int = 50,
    reviewer_note: str = "",
    excluded_reviewer: User | None = None,
) -> ReviewTask:
    """Moves a clip to NEEDS_REVIEW and opens a human review task."""
    with transaction.atomic():
        locked = Clip.all_objects.select_for_update().get(id=clip.id)
        if locked.verification_status not in (
            Clip.VerificationStatus.APPROVED,
            Clip.VerificationStatus.HIDDEN_PENDING_REVIEW,
        ):
            locked.verification_status = Clip.VerificationStatus.NEEDS_REVIEW
            locked.verification_step = "finalising"
            locked.save(
                update_fields=["verification_status", "verification_step", "updated_at"]
            )

        existing = ReviewTask.objects.filter(
            clip=locked,
            kind=kind,
            status__in=(ReviewTask.Status.OPEN, ReviewTask.Status.CLAIMED),
        ).first()
        if existing:
            if priority > existing.priority:
                existing.priority = priority
                existing.save(update_fields=["priority", "updated_at"])
            return existing

        task = ReviewTask.objects.create(
            clip=locked,
            kind=kind,
            priority=priority,
            status=ReviewTask.Status.OPEN,
            reviewer_note=reviewer_note,
            excluded_reviewer=excluded_reviewer,
        )
    return task


def mark_technical_error(clip: Clip, note: str = "") -> Clip:
    """Marks a corrupted/unreadable file as DRAFT with code=TECHNICAL (not a content rejection, no strike)."""
    Clip.all_objects.filter(id=clip.id).update(
        verification_status=Clip.VerificationStatus.DRAFT,
        verification_step="file_check",
        rejection_code="TECHNICAL",
        rejection_part="FILE",
        rejection_note=(note or "")[:200],
        rejection_final=True,
        rejection_reason=REASON_HEADLINES["TECHNICAL"],
    )
    clip.refresh_from_db()
    return clip


def _withdraw_rejected_media(clip_id, *, purge: bool) -> None:
    """Removes public copies and, when no appeal remains, the private copy too."""
    take_down_public_media(clip_id)
    if purge:
        purge_quarantined_media(
            list(
                UploadedMedia.objects.filter(
                    clip_attachments__clip_id=clip_id,
                    status__in=(UploadedMedia.Status.UPLOADED, UploadedMedia.Status.ATTACHED),
                )
            ),
            reason=f"clip {clip_id} rejected with no appeal left",
        )


def _finalize_human_rejection(
    clip: Clip,
    *,
    by: User,
    code: str,
    part: str,
    at_ms: int | None,
    media_index: int | None,
    user_note: str,
    strike: bool,
    final_status: str = Clip.VerificationStatus.REJECTED,
    task: ReviewTask | None = None,
    reviewer_note: str = "",
) -> Clip:
    """Internal helper shared by confirm_rejection(), reject(), and remove() — reviewer ONLY."""
    clean_code = code.strip().upper()
    clean_part = (part or ("IMAGE" if clip.format == Clip.FormatChoices.POST else "VISUALS")).strip().upper()
    clean_user_note = (user_note or "").strip()[:200]
    now = timezone.now()

    with transaction.atomic():
        locked = Clip.all_objects.select_for_update().select_related("creator").get(id=clip.id)
        locked.verification_status = final_status
        locked.rejection_code = clean_code
        locked.rejection_part = clean_part
        locked.rejection_media_index = media_index
        locked.rejection_at_ms = at_ms
        locked.rejection_note = clean_user_note
        locked.rejection_final = True
        locked.rejection_final_at = now
        locked.rejection_reason = REASON_HEADLINES.get(clean_code, "")
        locked.save(
            update_fields=[
                "verification_status",
                "rejection_code",
                "rejection_part",
                "rejection_media_index",
                "rejection_at_ms",
                "rejection_note",
                "rejection_final",
                "rejection_final_at",
                "rejection_reason",
                "updated_at",
            ]
        )

        # Record human-confirmed rejection hash so future exact duplicates are caught cheaply
        for att in ClipUploadAttachment.objects.filter(clip=locked).select_related("media"):
            if att.media.sha256:
                FingerprintDecision.objects.update_or_create(
                    sha256=att.media.sha256,
                    defaults={
                        "decision": FingerprintDecision.Decision.REJECTED,
                        "reason_code": clean_code,
                        "source_clip": locked,
                        "decided_at": now,
                    },
                )

        # The file is kept for the appeal window (purge_stale_uploads removes it
        # afterwards), unless no appeal is possible any more.
        purge_now = clean_code in NON_APPEALABLE_CODES or bool(
            task and task.kind == ReviewTask.Kind.APPEAL
        )
        transaction.on_commit(
            lambda cid=locked.id, purge=purge_now: _withdraw_rejected_media(cid, purge=purge)
        )

        # A final decision closes every other open task, so none can reverse it
        ReviewTask.objects.filter(
            clip=locked,
            status__in=(ReviewTask.Status.OPEN, ReviewTask.Status.CLAIMED),
        ).exclude(id=task.id if task else None).exclude(
            kind=ReviewTask.Kind.APPEAL
        ).update(status=ReviewTask.Status.DONE, decision="SUPERSEDED", done_at=now)

        if strike and locked.creator_id:
            Strike.objects.create(
                user=locked.creator,
                clip=locked,
                reason_code=clean_code,
                expires_at=now + timedelta(days=90),
            )
            refresh_user_trust_level(locked.creator)

        if task is not None:
            task.status = ReviewTask.Status.DONE
            task.claimed_by = by
            task.decision = final_status
            task.reason_code = clean_code
            task.user_note = clean_user_note
            if reviewer_note:
                task.reviewer_note = reviewer_note
            task.done_at = now
            task.save(
                update_fields=[
                    "status",
                    "claimed_by",
                    "decision",
                    "reason_code",
                    "user_note",
                    "reviewer_note",
                    "done_at",
                    "updated_at",
                ]
            )

        if task and task.kind == ReviewTask.Kind.APPEAL:
            Appeal.objects.filter(clip=locked).update(status=Appeal.Status.UPHELD)
        if task and task.kind == ReviewTask.Kind.REPORTED:
            ClipReport.objects.filter(
                clip=locked, status=ClipReport.Status.OPEN
            ).update(status=ClipReport.Status.UPHELD)

        rejected_clip = locked
        transaction.on_commit(
            lambda c=rejected_clip: notify_clip_needs_attention(
                c, is_final_rejection=True
            )
        )

    logger.info(
        "Clip %s finalized as %s by reviewer %s (code=%s, strike=%s)",
        clip.id,
        final_status,
        by.id,
        clean_code,
        strike,
    )
    return locked


def confirm_rejection(
    task: ReviewTask,
    *,
    by: User,
    code: str,
    part: str,
    at_ms: int | None = None,
    media_index: int | None = None,
    user_note: str = "",
    strike: bool = False,
    reviewer_note: str = "",
) -> Clip:
    """Human reviewer confirms an AUTO_REJECT proposal -> Clip becomes REJECTED (R-1)."""
    return _finalize_human_rejection(
        task.clip,
        by=by,
        code=code,
        part=part,
        at_ms=at_ms,
        media_index=media_index,
        user_note=user_note,
        strike=strike,
        final_status=Clip.VerificationStatus.REJECTED,
        task=task,
        reviewer_note=reviewer_note,
    )


class MediaUnavailable(Exception):
    """The clip's file has been purged, so it cannot be published."""


def overturn_rejection(task: ReviewTask, *, by: User, reviewer_note: str = "") -> Clip:
    """Human reviewer overturns an AUTO_REJECT or APPEAL -> publishes Clip & revokes any strike."""
    if has_purged_media(task.clip):
        raise MediaUnavailable(str(task.clip_id))

    # Publish first: if it fails, the task stays open and the strike untouched
    clip = publish(
        task.clip,
        by=f"reviewer:{by.id}",
        reopen=task.kind == ReviewTask.Kind.APPEAL,
    )

    with transaction.atomic():
        if task.kind == ReviewTask.Kind.APPEAL:
            Strike.objects.filter(clip=clip, revoked=False).update(revoked=True)
            Appeal.objects.filter(clip=clip).update(status=Appeal.Status.OVERTURNED)
            if clip.creator_id:
                refresh_user_trust_level(clip.creator)

        task.status = ReviewTask.Status.DONE
        task.claimed_by = by
        task.decision = "OVERTURNED"
        if reviewer_note:
            task.reviewer_note = reviewer_note
        task.done_at = timezone.now()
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
    return clip


def reject(
    clip: Clip,
    *,
    by: User,
    code: str,
    part: str,
    at_ms: int | None = None,
    media_index: int | None = None,
    user_note: str = "",
    strike: bool = False,
    task: ReviewTask | None = None,
    reviewer_note: str = "",
) -> Clip:
    """Human reviewer rejects a clip from NEEDS_REVIEW or APPEAL."""
    return _finalize_human_rejection(
        clip,
        by=by,
        code=code,
        part=part,
        at_ms=at_ms,
        media_index=media_index,
        user_note=user_note,
        strike=strike,
        final_status=Clip.VerificationStatus.REJECTED,
        task=task,
        reviewer_note=reviewer_note,
    )


def hide(clip: Clip, *, by: str = "reports") -> Clip:
    """Temporarily hides a previously approved clip while reports are reviewed."""
    Clip.all_objects.filter(id=clip.id).update(
        verification_status=Clip.VerificationStatus.HIDDEN_PENDING_REVIEW
    )
    FingerprintDecision.objects.filter(
        decision=FingerprintDecision.Decision.APPROVED,
        sha256__in=ClipUploadAttachment.objects.filter(clip=clip)
        .exclude(media__sha256="")
        .values("media__sha256"),
    ).delete()
    clip.refresh_from_db()
    logger.info("Clip %s hidden pending review (by=%s)", clip.id, by)
    return clip


def remove(
    clip: Clip,
    *,
    by: User,
    code: str,
    part: str,
    at_ms: int | None = None,
    media_index: int | None = None,
    user_note: str = "",
    strike: bool = True,
    task: ReviewTask | None = None,
    reviewer_note: str = "",
) -> Clip:
    """Human reviewer permanently removes a previously published clip (from reports or spot check)."""
    return _finalize_human_rejection(
        clip,
        by=by,
        code=code,
        part=part,
        at_ms=at_ms,
        media_index=media_index,
        user_note=user_note,
        strike=strike,
        final_status=Clip.VerificationStatus.REMOVED,
        task=task,
        reviewer_note=reviewer_note,
    )
