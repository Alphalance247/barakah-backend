"""Pydantic schemas for the Finite Daily Home Feed (/feed and /caught-up)."""
from typing import Literal
from ninja import Schema


class FeedClipSchema(Schema):
    id: str
    title: str
    video_src: str
    cdn_video_src: str
    poster_url: str
    scholar: str
    scholar_slug: str
    speaker_citation: str = ""
    uploader_email: str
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
    is_following: bool = False
    duration_seconds: int
    max_duration_seconds: int = 120


class FiniteFeedResponse(Schema):
    tab: Literal["explore", "following"]
    daily_limit: int
    extra_quota_granted: int = 0
    effective_limit: int
    watched_today: int
    remaining_today: int
    is_caught_up: bool
    fajr_cycle_date: str
    cdn_enabled: bool
    max_clip_duration_seconds: int = 120
    reset_time_label: str
    clips: list[FeedClipSchema]
