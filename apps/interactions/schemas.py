"""Pydantic schemas for Likes, Comments (/feed CommentsSheet), and Saved Collections (/saved)."""
from ninja import Schema
from pydantic import Field


class CreateCommentInput(Schema):
    text: str = Field(..., min_length=1, max_length=280)
    parent_id: str | None = None


class CommentOutput(Schema):
    id: str
    author: str
    avatar: str
    time_ago: str
    text: str
    likes: int
    is_liked: bool = False
    is_pinned: bool = False
    is_verified: bool = False
    reply_count: int = 0


class CreateCollectionInput(Schema):
    title: str = Field(..., min_length=1, max_length=120)
    reminder_label: str = ""
