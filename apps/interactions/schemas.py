"""Pydantic schemas for Likes, Comments (/feed CommentsSheet), and Saved Collections (/saved)."""
from ninja import Schema
from pydantic import Field
from apps.feed.schemas import FeedClipSchema


class CreateCommentInput(Schema):
    text: str = Field(..., min_length=1, max_length=280)
    parent_id: str | None = None


class CommentReplyOutput(Schema):
    id: str
    parent_id: str
    author: str
    author_username: str = ""
    avatar: str
    time_ago: str
    created_at_iso: str = ""
    text: str
    likes: int
    is_liked: bool = False
    is_verified: bool = False
    is_creator_author: bool = False
    can_delete: bool = False


class CommentOutput(Schema):
    id: str
    parent_id: str | None = None
    author: str
    author_username: str = ""
    avatar: str
    time_ago: str
    created_at_iso: str = ""
    text: str
    likes: int
    is_liked: bool = False
    is_pinned: bool = False
    is_verified: bool = False
    is_creator_author: bool = False
    can_delete: bool = False
    can_pin: bool = False
    reply_count: int = 0
    replies: list[CommentReplyOutput] = []


class ClipCommentsResponseSchema(Schema):
    clip_id: str
    allow_tadabbur: bool = True
    total_comments_count: int = 0
    is_clip_owner: bool = False
    comments: list[CommentOutput] = []


class CreateCollectionInput(Schema):
    title: str = Field(..., min_length=1, max_length=120)
    category: str = "collections"
    reminder_label: str = ""


class SavedCollectionItemSchema(Schema):
    id: str
    filter_category: str
    title: str
    clips_count: int
    is_private: bool = True
    reminder_enabled: bool = False
    reminder_label: str = ""
    top_badge_icon: str
    top_badge_filled: bool = False
    bottom_text: str
    bottom_icon: str = ""
    bottom_color_class: str = "text-on-surface-variant"
    thumbnails: list[str]
    video_urls: list[str] = []


class SavedReelItemSchema(Schema):
    id: str
    saved_id: str
    collection_id: str | None = None
    collection_ids: list[str] = []
    filter_category: str
    title: str
    scholar_name: str
    top_right_icon: str
    meta_icon: str
    meta_label: str
    image_url: str
    video_url: str
    alt: str
    duration_seconds: int = 180


class NextReflectionReminderSchema(Schema):
    title: str
    subtitle: str
    active: bool


class SavedOverviewResponseSchema(Schema):
    user: str
    filter_category: str
    query: str
    total_items: int
    total_collections_count: int
    total_saved_reels_count: int
    active_reminders_count: int
    next_reflection_reminder: NextReflectionReminderSchema
    collections: list[SavedCollectionItemSchema]
    saved_reels: list[SavedReelItemSchema]
    has_more: bool = False
    next_offset: int | None = None


class SavedWatchResponseSchema(Schema):
    collection_id: str | None = None
    collection_title: str = ""
    total_count: int
    initial_index: int = 0
    cursor: int = 0
    next_cursor: int | None = None
    has_more: bool = False
    clips: list[FeedClipSchema]
