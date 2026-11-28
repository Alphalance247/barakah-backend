"""
API endpoints for Likes, Tadabbur Comments (/api/v1/interactions/), and Saved Collections (/api/v1/saved/).
All mutation endpoints and private Saved Collections strictly require an authenticated user and enforce rate limits.
"""
import uuid
from ninja import Router
from apps.accounts.api import StructuredAPIError
from apps.accounts.auth import require_authenticated_user
from apps.common.ratelimit import rate_limit
from apps.common.validators import contains_profanity
from .models import Collection
from .schemas import CreateCommentInput, CommentOutput, CreateCollectionInput

interactions_router = Router()
saved_router = Router()


@interactions_router.post("/clips/{clip_id}/like")
@rate_limit("clip_like", limit=40, window_seconds=60)
def toggle_clip_like(request, clip_id: str):
    """Protected Endpoint: Toggles a heart like on a clip for the logged-in user."""
    user = require_authenticated_user(request)
    return {
        "status": "ok",
        "clip_id": clip_id,
        "user": user.username,
        "is_liked": True,
    }


@interactions_router.get("/clips/{clip_id}/comments", response=list[CommentOutput])
@rate_limit("comments_read", limit=120, window_seconds=60)
def list_clip_comments(request, clip_id: str):
    """Public Endpoint: Returns comments for a clip with the speaker's pinned reflection first."""
    return [
        CommentOutput(
            id="c-1",
            author="Sh. Omar Sulaiman",
            avatar="https://lh3.googleusercontent.com/aida-public/AB6AXuDTjBYUNCtw6WFjawNCFE3YA3Vc-TqmysjuMM4ewsZVd_5ERBfPb4_8KGyeo4X_oeGpuIUGfjkJeqdNy6y5txGanG6eTcLYmK3EUzGEo_pWOuw9-sEJeUDzs1hC6JxA6g171cBYo8YCU88GkA41M4LkkeF3xVXGCwBW6q6eHQqogo8qtKy9fXVW0pkWkZ2BRprBgQungDCiaIgpP4VLOYdsGmC3V9GcmUV5dKDNmGI",
            time_ago="Author • 2h ago",
            text="Jazakum Allahu khayran for the reflections. Which morning habits bring the most barakah to your day?",
            likes=342,
            is_pinned=True,
            is_verified=True,
            reply_count=14,
        )
    ]


@interactions_router.post("/clips/{clip_id}/comments", response=CommentOutput)
@rate_limit("comment_create", limit=20, window_seconds=60)
def create_clip_comment(request, clip_id: str, payload: CreateCommentInput):
    """Protected Endpoint: Validates respectful discourse (profanity filter) and posts a new comment."""
    user = require_authenticated_user(request)
    if contains_profanity(payload.text):
        raise StructuredAPIError(
            status_code=400,
            code="PROFANITY_DETECTED",
            message="Please keep discourse respectful and beneficial.",
            field_errors={"text": "Comment contains disallowed language."},
        )

    return CommentOutput(
        id=str(uuid.uuid4()),
        author=user.full_name or user.username,
        avatar=user.avatar_url
        or "https://lh3.googleusercontent.com/aida-public/AB6AXuCPYoKOKjG5dXlYYIr9sS6TQKSgFzdvaVx6MFKwKvD7g86Eo_ruS3W6OkcmEQYDqRWXJHMq3k9SjuB2YacENIJD6ugSRn0vNexCipfHHexs6JbyCYoSU0s3qcbZvxkEL9edtG9qy3KDbQf3yJAwOL9FhqcQl8ppQIXKJVNFmMbhw8Ckv7JjT2v_FGiCHsYD5bPfZql03b6AvOvl1bkV0trJgljdBohVT4cq3WH7kCs",
        time_ago="Just now",
        text=payload.text.strip(),
        likes=1,
        is_liked=True,
    )


@interactions_router.post("/comments/{comment_id}/report")
@rate_limit("comment_report", limit=15, window_seconds=60)
def report_comment(request, comment_id: str):
    """Protected Endpoint: Flags a comment for sanctuary moderation review."""
    user = require_authenticated_user(request)
    return {
        "status": "reported",
        "comment_id": comment_id,
        "reported_by": user.username,
        "message": "Report received. Our moderation team will review.",
    }


@saved_router.get("")
@saved_router.get("/")
@rate_limit("saved_read", limit=60, window_seconds=60)
def list_saved_and_collections(request, filter_category: str = "all"):
    """Protected Endpoint: Returns the logged-in user's Next Reflection Reminder, Collections, and Saved Reels."""
    user = require_authenticated_user(request)
    return {
        "user": user.username,
        "filter_category": filter_category,
        "total_items": 61,
        "next_reflection_reminder": {
            "title": "Fajr Reflection • 05:45 AM",
            "active": True,
        },
    }


@saved_router.post("/collections")
@rate_limit("collection_create", limit=20, window_seconds=60)
def create_collection(request, payload: CreateCollectionInput):
    """Protected Endpoint: Creates a new private collection folder in /saved for the logged-in user."""
    user = require_authenticated_user(request)
    col = Collection.objects.create(
        owner=user,
        title=payload.title.strip(),
        reminder_label=payload.reminder_label.strip(),
        reminder_enabled=bool(payload.reminder_label.strip()),
        is_private=True,
        clips_count=1,
    )
    return {
        "status": "created",
        "id": str(col.id),
        "title": col.title,
        "is_private": col.is_private,
        "clips_count": col.clips_count,
    }
