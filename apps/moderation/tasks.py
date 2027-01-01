"""
Automated upload verification pipeline runner (`verify_submission`) & async dispatcher (§5, §10.2).

Runs stages S1 -> S2 -> S4 -> S5 -> S7 -> S8 -> S9, updating `Clip.verification_step` (R-2)
at every transition and recording a complete `ModerationRun` audit trail.
NEVER calls `reject()` directly (R-1: machine rejections are strictly proposals -> `AUTO_REJECTED`).
"""
import logging
import re
import time

from django.conf import settings
from django.utils import timezone

from apps.common import background
from apps.common.validators import contains_profanity
from apps.content.models import Clip, ClipUploadAttachment
from apps.moderation.ai.client import AiResult, SubmissionText, classify, classify_text_only
from apps.moderation.decision import Decision, PriorStageResults, decide
from apps.moderation.media import prepare_for_ai, probe_and_normalize
from apps.moderation.models import FingerprintDecision, MediaFingerprint, ModerationRun, ReviewTask
from apps.moderation.services import (
    mark_technical_error,
    propose_rejection,
    publish,
    send_to_review,
    set_step,
)

logger = logging.getLogger(__name__)

URL_SPAM_RE = re.compile(
    r"(?:https?://|www\.|bit\.ly/|tinyurl\.com/|wa\.me/|t\.me/)",
    re.IGNORECASE,
)
# Matches actual phone/WhatsApp contact numbers (e.g. +234 801 234 5678, 0801-234-5678, (555) 123-4567)
# without false-triggering on dates (2026-12-28) or Quran verse ranges (2:255-257).
PHONE_SPAM_RE = re.compile(
    r"(?:(?:\+\d{1,3}[\s\-()]?)(?:\d[\s\-()]?){8,13}\d|\b0\d{2,3}[\s\-]?\d{3,4}[\s\-]?\d{3,4}\b|\(\d{3}\)[\s\-]?\d{3}[\s\-]?\d{4})"
)


def _check_text_s4(caption: str, title: str, topics: list[str]) -> tuple[str | None, str | None]:
    """S4 deterministic text check: profanity & explicit spam links/commercial phone numbers."""
    combined = " ".join([title or "", caption or "", " ".join(topics or [])])
    if contains_profanity(combined):
        return "PROFANITY", "CAPTION"
    if URL_SPAM_RE.search(caption or "") or PHONE_SPAM_RE.search(caption or ""):
        return "SPAM", "CAPTION"
    return None, None


def verify_submission(clip_id: str) -> ModerationRun | None:
    """
    Executes the full verification pipeline for a submitted Clip.
    Always fails closed to `NEEDS_REVIEW` on unexpected errors (never auto-approves on failure).
    """
    started_at = timezone.now()
    t0 = time.monotonic()

    clip = (
        Clip.all_objects.select_related("creator")
        .filter(id=clip_id)
        .first()
    )
    if not clip:
        logger.warning("verify_submission: clip %s not found", clip_id)
        return None

    # Idempotency guard: skip clips already finalized
    if clip.verification_status in (
        Clip.VerificationStatus.APPROVED,
        Clip.VerificationStatus.REJECTED,
        Clip.VerificationStatus.REMOVED,
    ):
        return None

    attempt_num = ModerationRun.objects.filter(clip=clip).count() + 1
    run = ModerationRun.objects.create(
        clip=clip,
        attempt=attempt_num,
        started_at=started_at,
        outcome=ModerationRun.Outcome.HUMAN_REVIEW,
        decided_by=ModerationRun.DecidedBy.PIPELINE,
        stage_results={},
    )
    stage_log: dict = {}

    try:
        attachments = list(
            ClipUploadAttachment.objects.filter(clip=clip)
            .select_related("media")
            .order_by("order_index", "created_at")
        )
        uploads = [a.media for a in attachments]
        is_image_post = clip.format == Clip.FormatChoices.POST or (
            bool(uploads) and uploads[0].media_type == "image"
        )

        # ── S1: File checks (EXIF strip, ffprobe, auto-trim <=180s, SHA-256) ──────────────
        set_step(clip, "file_check")
        if not uploads:
            mark_technical_error(clip, "No uploaded media files attached to this submission.")
            stage_log["S1"] = {"ok": False, "error": "no_media"}
            _finish_run(run, ModerationRun.Outcome.ERROR, "TECHNICAL", stage_log, t0)
            return run

        for upload in uploads:
            probe = probe_and_normalize(upload)
            if not probe.ok:
                mark_technical_error(clip, probe.error)
                stage_log["S1"] = {"ok": False, "error": probe.error}
                _finish_run(run, ModerationRun.Outcome.ERROR, "TECHNICAL", stage_log, t0)
                return run

        # Store server-measured duration for videos (fixes G2: never trust client-claimed duration)
        if not is_image_post and uploads[0].duration_ms:
            max_seconds = int(getattr(settings, "BARAKAH_MAX_CLIP_DURATION_SECONDS", 180))
            measured_secs = max(1, min(max_seconds, int(round(uploads[0].duration_ms / 1000))))
            Clip.all_objects.filter(id=clip.id).update(duration_seconds=measured_secs)
            clip.duration_seconds = measured_secs

        stage_log["S1"] = {
            "ok": True,
            "files": len(uploads),
            "duration_ms": uploads[0].duration_ms,
        }

        # ── S2: Exact-match SHA-256 lookup against previous human/approved decisions ──────
        set_step(clip, "safety_check")
        hashes = [u.sha256 for u in uploads if u.sha256]
        prior = PriorStageResults(is_image_post=is_image_post)
        media_already_approved = False

        if hashes:
            # Record SHA-256 fingerprints
            for u in uploads:
                if u.sha256:
                    MediaFingerprint.objects.get_or_create(
                        media=u,
                        kind=MediaFingerprint.Kind.SHA256,
                        value=u.sha256,
                    )

            rejected_fp = FingerprintDecision.objects.filter(
                sha256__in=hashes,
                decision=FingerprintDecision.Decision.REJECTED,
            ).first()
            if rejected_fp:
                stage_log["S2"] = {"match": "REJECTED", "reason": rejected_fp.reason_code}
                prior.rejected_code = "DUPLICATE_REJECTED"
                prior.rejected_part = "IMAGE" if is_image_post else "VISUALS"
                prior.strike_recommended = True
                prior.is_duplicate_confirmed = True
                decision = decide(None, prior, clip.creator.trust_level)
                set_step(clip, "finalising")
                propose_rejection(clip, decision, is_duplicate_confirmed=True)
                _finish_run(run, ModerationRun.Outcome.REJECT, decision.reason_code or "", stage_log, t0)
                return run

            approved_count = FingerprintDecision.objects.filter(
                sha256__in=hashes,
                decision=FingerprintDecision.Decision.APPROVED,
            ).count()
            if approved_count == len(set(hashes)):
                media_already_approved = True
                stage_log["S2"] = {"match": "APPROVED_REUSE"}
            else:
                stage_log["S2"] = {"match": "NONE"}

        # ── S4: Deterministic Text Checks (Profanity & Spam) ──────────────────────────────
        set_step(clip, "content_review")
        text_code, text_part = _check_text_s4(
            clip.caption,
            clip.title,
            clip.topic_tags if isinstance(clip.topic_tags, list) else [],
        )
        if text_code:
            stage_log["S4"] = {"rejected": text_code}
            prior.rejected_code = text_code
            prior.rejected_part = text_part  # type: ignore[assignment]
            decision = decide(None, prior, clip.creator.trust_level)
            set_step(clip, "finalising")
            propose_rejection(clip, decision)
            _finish_run(run, ModerationRun.Outcome.REJECT, text_code, stage_log, t0)
            return run
        stage_log["S4"] = {"ok": True}

        # ── S5 + S7 + S8: Prepare Media & Run Gemini AI Check ─────────────────────────────
        sub_text = SubmissionText(
            title=clip.title,
            caption=clip.caption,
            topics=clip.topic_tags if isinstance(clip.topic_tags, list) else [],
        )

        if media_already_approved:
            ai_result: AiResult = classify_text_only(sub_text, escalate=False)
            stage_log["S5"] = {"skipped": "exact_match_approved_media"}
        else:
            prepared = prepare_for_ai(uploads)
            prior.frame_timestamps_ms = prepared.frame_timestamps_ms
            for idx, phash in enumerate(prepared.frame_phashes):
                ts = prepared.frame_timestamps_ms[idx] if idx < len(prepared.frame_timestamps_ms) else None
                MediaFingerprint.objects.create(
                    media=uploads[0],
                    kind=MediaFingerprint.Kind.FRAME_PHASH,
                    value=f"{phash:016x}",
                    frame_ts_ms=ts,
                )
            stage_log["S5"] = {
                "frames": len(prepared.frames),
                "has_audio": bool(prepared.audio),
                "fallback_video": bool(prepared.fallback_video_bytes),
            }
            # Never ask the model to approve a video it cannot see or hear
            if prepared.kind == "video" and (
                not (prepared.frames or prepared.fallback_video_bytes) or prepared.audio_missing
            ):
                note = "Could not extract the video or audio for automated checks."
                stage_log["S5"]["error"] = note
                set_step(clip, "finalising")
                send_to_review(clip, kind=ReviewTask.Kind.UNCERTAIN, reviewer_note=note)
                _finish_run(run, ModerationRun.Outcome.HUMAN_REVIEW, "", stage_log, t0)
                return run

            ai_result = classify(prepared, sub_text, escalate=False)

        decision = decide(
            ai_result.verdict,
            prior,
            clip.creator.trust_level,
            ai_blocked=ai_result.blocked,
        )

        # S8 Second opinion on UNCERTAIN (escalate from Flash-Lite -> Flash)
        escalated = False
        if decision.outcome == "UNCERTAIN":
            escalated = True
            if media_already_approved:
                esc_result = classify_text_only(sub_text, escalate=True)
            else:
                esc_result = classify(prepared, sub_text, escalate=True)

            # Accumulate tokens & cost from both calls
            ai_result = AiResult(
                verdict=esc_result.verdict,
                blocked=esc_result.blocked,
                model=esc_result.model,
                prompt_version=esc_result.prompt_version,
                tokens_prompt=ai_result.tokens_prompt + esc_result.tokens_prompt,
                tokens_cached=ai_result.tokens_cached + esc_result.tokens_cached,
                tokens_output=ai_result.tokens_output + esc_result.tokens_output,
                tokens_thinking=ai_result.tokens_thinking + esc_result.tokens_thinking,
                cost_usd=ai_result.cost_usd + esc_result.cost_usd,
                latency_ms=ai_result.latency_ms + esc_result.latency_ms,
                error=esc_result.error,
            )
            decision = decide(
                ai_result.verdict,
                prior,
                clip.creator.trust_level,
                ai_blocked=ai_result.blocked,
            )
            if decision.outcome == "UNCERTAIN":
                decision = Decision(outcome="HUMAN_REVIEW")

        # ── S9: Apply final pipeline decision (R-1: NEVER call reject() from pipeline!) ───
        set_step(clip, "finalising")
        stage_log["S7_S8"] = {
            "model": ai_result.model,
            "escalated": escalated,
            "blocked": ai_result.blocked,
            "error": ai_result.error,
            "outcome": decision.outcome,
            "reason_code": decision.reason_code,
        }

        if decision.outcome == "APPROVE":
            publish(clip, by="pipeline")
            run_outcome = ModerationRun.Outcome.APPROVE
        elif decision.outcome == "REJECT":
            propose_rejection(clip, decision)
            run_outcome = ModerationRun.Outcome.REJECT
        else:
            kind = (
                ReviewTask.Kind.SAFETY_BLOCK
                if ai_result.blocked
                else ReviewTask.Kind.UNCERTAIN
            )
            priority = 100 if ai_result.blocked else 50
            send_to_review(
                clip,
                kind=kind,
                priority=priority,
                reviewer_note=ai_result.error[:300] if ai_result.error else "",
            )
            run_outcome = ModerationRun.Outcome.HUMAN_REVIEW

        _finish_run(
            run,
            run_outcome,
            decision.reason_code or "",
            stage_log,
            t0,
            ai_result=ai_result,
            escalated=escalated,
        )
        return run

    except Exception as exc:
        logger.exception("Unhandled error during verify_submission(%s); failing closed", clip_id)
        stage_log["error"] = str(exc)
        send_to_review(
            clip,
            kind=ReviewTask.Kind.UNCERTAIN,
            priority=50,
            reviewer_note=f"Pipeline exception: {exc}"[:300],
        )
        _finish_run(run, ModerationRun.Outcome.ERROR, "", stage_log, t0)
        return run


def _finish_run(
    run: ModerationRun,
    outcome: str,
    reason_code: str,
    stage_results: dict,
    started_monotonic: float,
    *,
    ai_result: AiResult | None = None,
    escalated: bool = False,
) -> None:
    run.finished_at = timezone.now()
    run.outcome = outcome
    run.reason_code = reason_code
    run.stage_results = stage_results
    run.latency_ms = int((time.monotonic() - started_monotonic) * 1000)
    run.escalated = escalated
    if ai_result is not None:
        run.ai_model = ai_result.model
        run.ai_prompt_version = ai_result.prompt_version
        run.ai_raw = ai_result.verdict.model_dump() if ai_result.verdict else {}
        run.tokens_prompt = ai_result.tokens_prompt
        run.tokens_cached = ai_result.tokens_cached
        run.tokens_output = ai_result.tokens_output
        run.tokens_thinking = ai_result.tokens_thinking
        run.cost_usd = ai_result.cost_usd
    run.save()


def enqueue_verification(clip_id: str) -> None:
    """
    Dispatches `verify_submission(clip_id)` asynchronously on the bounded background queue
    (or inline when `MODERATION_SYNC_MODE=True` in tests) so HTTP submit returns immediately
    and the frontend shows live step-by-step progress (R-2).
    """
    if getattr(settings, "MODERATION_SYNC_MODE", False):
        verify_submission(str(clip_id))
        return

    background.submit("media", verify_submission, str(clip_id))
