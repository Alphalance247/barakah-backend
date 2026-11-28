"""Pydantic schemas for the Finite Daily Home Feed (/feed and /caught-up)."""
from typing import Literal
from ninja import Schema


class FeedClipSchema(Schema):
    id: str
    video_src: str
    poster_url: str
    scholar: str
    scholar_slug: str
    institute: str
    avatar: str
    arabic_ayah: str
    ayah_ref: str
    caption: str
    tags: list[str]
    likes_count: int
    comments_count: int
    saves_count: int
    max_duration_seconds: int = 90


class FiniteFeedResponse(Schema):
    tab: Literal["explore", "following"]
    daily_limit: int
    watched_today: int
    remaining_today: int
    is_caught_up: bool
    reset_time_label: str
    clips: list[FeedClipSchema]
