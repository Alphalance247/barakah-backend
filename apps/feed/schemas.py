"""Pydantic schemas for the Finite Daily Home Feed (/feed and /caught-up)."""
from typing import Literal
from ninja import Schema


class FeedClipSchema(Schema):
    id: str
    slot_index: int = 0
    title: str
    video_src: str
    cdn_video_src: str
    hls_url: str = ""
    poster_url: str
    media_type: Literal["VIDEO", "IMAGE"] = "VIDEO"
    media_urls: list[str] = []
    aspect_ratio: str = "9:16"
    scholar: str
    scholar_slug: str
    speaker_citation: str = ""
    topic_label: str = ""
    is_own_upload: bool = False
    is_verified: bool = False
    institute: str
    avatar: str = ""
    arabic_ayah: str = ""
    ayah_ref: str = ""
    caption: str
    tags: list[str]
    likes_count: int
    comments_count: int
    saves_count: int
    reshares_count: int
    is_liked: bool = False
    is_saved: bool = False
    is_reshared: bool = False
    is_following: bool = False
    duration_seconds: int
    max_duration_seconds: int = 180


class FiniteFeedResponse(Schema):
    tab: Literal["explore", "following"]
    daily_limit: int
    extra_quota_granted: int = 0
    max_daily_extra_quota: int = 20
    can_extend_today: bool = True
    effective_limit: int
    watched_today: int
    carried_watched_count: int = 0
    remaining_today: int
    total_deck_count: int = 0
    cursor: int = 0
    next_cursor: int | None = None
    has_more: bool = False
    resume_slot_index: int = 0
    initial_local_index: int = 0
    is_caught_up: bool
    fajr_cycle_date: str
    cdn_enabled: bool
    max_clip_duration_seconds: int = 180
    reset_time_label: str
    clips: list[FeedClipSchema]
