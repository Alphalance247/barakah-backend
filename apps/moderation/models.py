"""
Models for Barakah Automated Content Verification & Human Review Queue.
Implements ModerationRun, MediaFingerprint, FingerprintDecision, ClipReport,
ReviewTask, Strike, and Appeal per docs/moderation/content-verification-plan.md.
"""
from decimal import Decimal
from django.conf import settings
from django.db import models
from apps.common.models import TimeStampedUUIDModel
from apps.content.models import Clip, UploadedMedia


class ModerationRun(TimeStampedUUIDModel):
    """Audit record for each automated or human verification attempt on a Clip."""

    class Outcome(models.TextChoices):
        APPROVE = "APPROVE", "Approved"
        REJECT = "REJECT", "Proposed / Confirmed Rejection"
        HUMAN_REVIEW = "HUMAN_REVIEW", "Sent to Human Review"
        ERROR = "ERROR", "Technical / Processing Error"

    class DecidedBy(models.TextChoices):
        PIPELINE = "PIPELINE", "Automated Pipeline"
        REVIEWER = "REVIEWER", "Human Reviewer"
        APPEAL = "APPEAL", "Appeal Reviewer"
        REPORT = "REPORT", "Report Action"

    clip = models.ForeignKey(
        Clip,
        on_delete=models.CASCADE,
        related_name="moderation_runs",
    )
    attempt = models.PositiveSmallIntegerField(default=1)
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True, blank=True)
    outcome = models.CharField(
        max_length=20,
        choices=Outcome.choices,
        default=Outcome.HUMAN_REVIEW,
    )
    decided_by = models.CharField(
        max_length=16,
        choices=DecidedBy.choices,
        default=DecidedBy.PIPELINE,
    )
    reason_code = models.CharField(max_length=32, blank=True, default="")
    stage_results = models.JSONField(default=dict, blank=True)
    ai_model = models.CharField(max_length=80, blank=True, default="")
    ai_prompt_version = models.CharField(max_length=24, blank=True, default="")
    ai_raw = models.JSONField(default=dict, blank=True)
    escalated = models.BooleanField(default=False)
    tokens_prompt = models.PositiveIntegerField(default=0)
    tokens_cached = models.PositiveIntegerField(default=0)
    tokens_output = models.PositiveIntegerField(default=0)
    tokens_thinking = models.PositiveIntegerField(default=0)
    cost_usd = models.DecimalField(
        max_digits=10,
        decimal_places=6,
        default=Decimal("0.000000"),
    )
    latency_ms = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"Run #{self.attempt} [{self.outcome}] for Clip {self.clip_id}"


class MediaFingerprint(TimeStampedUUIDModel):
    """Exact SHA-256 and per-frame perceptual hashes for deduplication and repost matching."""

    class Kind(models.TextChoices):
        SHA256 = "SHA256", "SHA-256 File Hash"
        FRAME_PHASH = "FRAME_PHASH", "64-bit Frame Perceptual Hash"

    media = models.ForeignKey(
        UploadedMedia,
        on_delete=models.CASCADE,
        related_name="fingerprints",
    )
    kind = models.CharField(max_length=16, choices=Kind.choices)
    value = models.CharField(max_length=64, db_index=True)
    frame_ts_ms = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["kind", "value"]),
        ]


class FingerprintDecision(TimeStampedUUIDModel):
    """Caches human-confirmed or approved decisions by exact SHA-256 hash."""

    class Decision(models.TextChoices):
        APPROVED = "APPROVED", "Approved"
        REJECTED = "REJECTED", "Rejected"

    sha256 = models.CharField(max_length=64, unique=True, db_index=True)
    decision = models.CharField(max_length=16, choices=Decision.choices)
    reason_code = models.CharField(max_length=32, blank=True, default="")
    source_clip = models.ForeignKey(
        Clip,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="fingerprint_decisions",
    )
    decided_at = models.DateTimeField()

    class Meta:
        ordering = ["-decided_at"]

    def __str__(self) -> str:
        return f"{self.sha256[:12]}… -> {self.decision}"


class ClipReport(TimeStampedUUIDModel):
    """Community report on a published clip with trust-weighted auto-hide."""

    class Category(models.TextChoices):
        NOT_ISLAMIC = "NOT_ISLAMIC", "Not Islamic content"
        IMMODEST = "IMMODEST", "Modesty concern"
        MUSIC = "MUSIC", "Musical instruments"
        INAPPROPRIATE = "INAPPROPRIATE", "Inappropriate / unsafe"
        HATE_OR_MOCKERY = "HATE_OR_MOCKERY", "Hate or mockery"
        EXTREMISM = "EXTREMISM", "Extremism or incitement"
        SPAM = "SPAM", "Spam or promotion"
        OTHER = "OTHER", "Other"

    class Status(models.TextChoices):
        OPEN = "OPEN", "Open"
        UPHELD = "UPHELD", "Upheld"
        DISMISSED = "DISMISSED", "Dismissed"

    clip = models.ForeignKey(
        Clip,
        on_delete=models.CASCADE,
        related_name="reports",
    )
    reporter = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="clip_reports",
    )
    category = models.CharField(max_length=24, choices=Category.choices)
    note = models.CharField(max_length=300, blank=True, default="")
    weight = models.DecimalField(
        max_digits=4,
        decimal_places=2,
        default=Decimal("1.00"),
    )
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.OPEN,
        db_index=True,
    )

    class Meta:
        unique_together = ("clip", "reporter")
        ordering = ["-created_at"]


class ReviewTask(TimeStampedUUIDModel):
    """
    Human review queue task. Every AI-proposed rejection creates an AUTO_REJECT task (R-1)
    so no clip is ever finally rejected without a human reviewer confirming it.
    """

    class Kind(models.TextChoices):
        AUTO_REJECT = "AUTO_REJECT", "Confirm Proposed Rejection"
        UNCERTAIN = "UNCERTAIN", "Uncertain — Needs Human Look"
        REPORTED = "REPORTED", "Community Reported"
        APPEAL = "APPEAL", "Second Review (Appeal)"
        SPOT_CHECK = "SPOT_CHECK", "Random Quality Spot Check"
        SAFETY_BLOCK = "SAFETY_BLOCK", "AI Safety Filter Block"

    class Status(models.TextChoices):
        OPEN = "OPEN", "Open"
        CLAIMED = "CLAIMED", "Claimed"
        DONE = "DONE", "Completed"

    clip = models.ForeignKey(
        Clip,
        on_delete=models.CASCADE,
        related_name="review_tasks",
    )
    kind = models.CharField(max_length=20, choices=Kind.choices, db_index=True)
    priority = models.PositiveSmallIntegerField(default=50, db_index=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.OPEN,
        db_index=True,
    )
    claimed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="claimed_review_tasks",
    )
    claimed_at = models.DateTimeField(null=True, blank=True)
    decision = models.CharField(max_length=32, blank=True, default="")
    reason_code = models.CharField(max_length=32, blank=True, default="")

    # Pre-filled proposal from automated pipeline (for AUTO_REJECT tasks)
    proposed_code = models.CharField(max_length=32, blank=True, default="")
    proposed_part = models.CharField(max_length=20, blank=True, default="")
    proposed_at_ms = models.PositiveIntegerField(null=True, blank=True)
    proposed_media_index = models.PositiveSmallIntegerField(null=True, blank=True)
    strike_recommended = models.BooleanField(default=False)

    reviewer_note = models.TextField(blank=True, default="")
    user_note = models.CharField(max_length=200, blank=True, default="")
    excluded_reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="excluded_appeal_tasks",
        help_text="For appeals, prevents the original reviewer from claiming the second review.",
    )
    done_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-priority", "created_at"]
        indexes = [
            models.Index(fields=["status", "priority", "created_at"]),
        ]

    def __str__(self) -> str:
        return f"[{self.kind} P{self.priority}] {self.status} — Clip {self.clip_id}"


class Strike(TimeStampedUUIDModel):
    """Account strike — ONLY issued after human confirmation (R-1), expires in 90 days."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="strikes",
    )
    clip = models.ForeignKey(
        Clip,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="strikes",
    )
    reason_code = models.CharField(max_length=32)
    expires_at = models.DateTimeField()
    revoked = models.BooleanField(default=False)

    class Meta:
        ordering = ["-created_at"]


class Appeal(TimeStampedUUIDModel):
    """One-time second review request by the uploader on a final rejection."""

    class Status(models.TextChoices):
        OPEN = "OPEN", "Open"
        UPHELD = "UPHELD", "Upheld"
        OVERTURNED = "OVERTURNED", "Overturned"

    clip = models.OneToOneField(
        Clip,
        on_delete=models.CASCADE,
        related_name="appeal",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="appeals",
    )
    message = models.CharField(max_length=300, blank=True, default="")
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.OPEN,
    )

    class Meta:
        ordering = ["-created_at"]
