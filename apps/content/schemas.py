"""Pydantic schemas for 2-Step Upload (/submit) and Topic Library (/library)."""
from typing import Literal
from ninja import Schema
from pydantic import Field
from apps.feed.schemas import FeedClipSchema


class SubmitClipInput(Schema):
    format: Literal["REEL", "POST"] = "REEL"
    aspect_ratio: Literal["9:16", "1:1", "fill", "fit"] = "fill"
    caption: str = Field(..., min_length=1, max_length=1000)
    upload_ids: list[str] = Field(..., min_length=1, max_length=10)
    topics: list[str] = Field(default_factory=lambda: ["Quran Tadabbur"])
    quran_reference: str = Field(default="", max_length=140)
    audio_track: str = Field(default="", max_length=200)
    location_name: str = Field(default="", max_length=160)
    allow_tadabbur: bool = True
    share_global_explore: bool = True
    ai_audio_transcription: bool = True


class SubmitClipOutput(Schema):
    submission_id: str
    verification_status: str
    verification_step: str
    message: str


class DiscardUploadsInput(Schema):
    """Upload ids the client is handing back after a failed multi-file upload."""

    upload_ids: list[str] = Field(..., min_length=1, max_length=20)


class DiscardUploadsOutput(Schema):
    discarded: int


class DeleteClipOutput(Schema):
    status: str
    clip_id: str
    message: str
    deleted_at_iso: str = ""
    # When the grace period ends. The client shows an undo affordance until then.
    restore_until_iso: str = ""


class LibraryPopularClipSchema(Schema):
    id: str
    filter_key: str
    category: str
    title: str
    speaker: str
    speaker_slug: str
    speaker_citation: str = ""
    duration: str
    duration_seconds: int
    views: str
    views_count: int
    saves_count: int
    image_url: str
    video_url: str
    is_saved: bool = False
    created_at_iso: str


class LibraryExploreClipSchema(Schema):
    id: str
    filter_key: str
    category: str
    title: str
    speaker: str
    speaker_slug: str
    speaker_citation: str = ""
    duration: str
    duration_seconds: int
    views: str
    views_count: int
    saves_count: int
    alt: str
    image_url: str
    video_url: str
    is_saved: bool = False
    created_at_iso: str


class LibraryResponseSchema(Schema):
    query: str
    active_filter: str
    sort_by: str
    total_popular_count: int
    total_explore_count: int
    curated_and_verified: bool = True
    popular_clips: list[LibraryPopularClipSchema]
    explore_clips: list[LibraryExploreClipSchema]
    has_more: bool = False
    next_offset: int | None = None
    browse_cap: int = 30
    capped_for_mindful_browse: bool = False


class PopularThisWeekClipSchema(Schema):
    id: str
    filter_category: str
    badge_label: str
    is_top_saved: bool = False
    title: str
    speaker: str
    speaker_slug: str
    speaker_citation: str = ""
    duration: str
    duration_seconds: int
    views: str
    views_count: int
    saves_count: int
    image_url: str
    video_url: str
    is_saved: bool = False
    created_at_iso: str


class PopularThisWeekResponseSchema(Schema):
    category: str
    sort_by: str
    total_count: int
    period_label: str = "Past 7 Days"
    verified_authentic: bool = True
    clips: list[PopularThisWeekClipSchema]
    has_more: bool = False
    next_offset: int | None = None


class LibraryWatchResponseSchema(Schema):
    source: str = "explore"
    context_title: str = "Library"
    back_href: str = "/library"
    total_count: int
    initial_index: int = 0
    cursor: int = 0
    next_cursor: int | None = None
    has_more: bool = False
    clips: list[FeedClipSchema]


class ClipSharePreviewSchema(Schema):
    id: str
    title: str
    caption: str
    topic_label: str
    filter_key: str
    scholar: str
    creator_username: str
    creator_avatar_url: str = ""
    is_verified: bool = True
    media_type: Literal["VIDEO", "IMAGE"] = "VIDEO"
    duration_seconds: int = 60
    duration_label: str = "1:00"
    poster_url: str = ""
    thumbnail_url: str = ""
    image_src: str = ""
    video_url: str = ""
    views_count: int = 0
    likes_count: int = 0
    saves_count: int = 0
    created_at_iso: str = ""
