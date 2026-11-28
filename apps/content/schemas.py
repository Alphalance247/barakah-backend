"""Pydantic schemas for 2-Step Upload (/submit) and Topic Library (/library)."""
from typing import Literal
from ninja import Schema
from pydantic import Field


class SubmitClipInput(Schema):
    format: Literal["REEL", "POST", "LECTURE URL"] = "REEL"
    aspect_ratio: Literal["9:16", "1:1"] = "9:16"
    caption: str = Field(..., min_length=1, max_length=1000)
    duration_seconds: int = Field(default=60, ge=1, le=90)
    lecture_url: str = ""
    topics: list[str] = Field(default_factory=lambda: ["Quran Tadabbur"])
    scholar_name: str = Field(..., min_length=2, max_length=150)
    quran_reference: str = ""
    audio_track: str = ""
    location_name: str = ""
    allow_tadabbur: bool = True
    share_global_explore: bool = True
    ai_audio_transcription: bool = True


class SubmitClipOutput(Schema):
    submission_id: str
    verification_status: str
    estimated_verification_time: str
    message: str


class LibraryPopularClipSchema(Schema):
    id: str
    filter_key: str
    category: str
    title: str
    speaker: str
    speaker_slug: str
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


class AdhkarAudioDrawerSchema(Schema):
    title: str
    reciter: str
    duration: str
    audio_url: str


class LibraryResponseSchema(Schema):
    query: str
    active_filter: str
    sort_by: str
    total_popular_count: int
    total_explore_count: int
    curated_and_verified: bool = True
    popular_clips: list[LibraryPopularClipSchema]
    explore_clips: list[LibraryExploreClipSchema]
    adhkar_audio_drawer: AdhkarAudioDrawerSchema
