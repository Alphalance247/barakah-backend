"""Pydantic schemas for Moderation Review Queue, Submissions Progress (R-2), Rejections (R-3), Appeals, and Reports."""
from typing import Literal
from ninja import Schema
from pydantic import Field


class ProgressStepSchema(Schema):
    key: str
    label: str
    description: str
    state: Literal["done", "active", "pending", "error"]
    median_seconds: int = 10


class StrikeNoticeSchema(Schema):
    given: bool = True
    active_strikes: int
    expires_at: str
    notice: str


class RejectionFeedbackSchema(Schema):
    code: str
    final: bool
    headline: str
    part: str
    part_label: str
    media_index: int | None = None
    at_ms: int | None = None
    at_label: str = ""
    note: str = ""
    fix: str
    guideline_url: str
    strike: StrikeNoticeSchema | None = None
    can_appeal: bool = False
    appeal_deadline: str | None = None
    appeal_status: str | None = None
    preview_url: str = ""


class SubmissionStatusResponseSchema(Schema):
    id: str
    title: str
    caption: str
    format: str
    status: str
    step: str
    steps: list[ProgressStepSchema]
    step_started_at: str | None = None
    eta_seconds: int = 0
    is_image_post: bool = False
    media_count: int = 0
    thumbnail_url: str = ""
    media_urls: list[str] = []
    public_url: str = ""
    rejection: RejectionFeedbackSchema | None = None
    created_at_iso: str


class SubmissionSummaryItemSchema(Schema):
    id: str
    title: str
    format: str
    status: str
    status_label: str
    step: str
    thumbnail_url: str = ""
    rejection_code: str = ""
    rejection_final: bool = False
    created_at_iso: str


class AppealInput(Schema):
    message: str = Field(default="", max_length=300)


class ClipReportInput(Schema):
    category: Literal[
        "NOT_ISLAMIC",
        "IMMODEST",
        "MUSIC",
        "INAPPROPRIATE",
        "HATE_OR_MOCKERY",
        "EXTREMISM",
        "SPAM",
        "OTHER",
    ]
    note: str = Field(default="", max_length=300)


class ReviewDecisionInput(Schema):
    action: Literal[
        "approve",
        "confirm_rejection",
        "overturn_rejection",
        "reject",
        "remove",
        "dismiss_report",
    ]
    reason_code: str = Field(default="", max_length=32)
    part: str = Field(default="", max_length=20)
    at_ms: int | None = Field(default=None, ge=0)
    media_index: int | None = Field(default=None, ge=0)
    user_note: str = Field(default="", max_length=200)
    reviewer_note: str = Field(default="", max_length=500)
    strike: bool = False
