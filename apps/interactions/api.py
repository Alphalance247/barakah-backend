"""
API endpoints for Likes, Tadabbur Comments (/api/v1/interactions/), and Saved Collections (/api/v1/saved/).
"""
import uuid
from ninja import Router
from ninja.errors import HttpError
from apps.common.validators import contains_profanity
from .schemas import CreateCommentInput, CommentOutput, CreateCollectionInput

interactions_router = Router()
saved_router = Router()


@interactions_router.post("/clips/{clip_id}/like")
def toggle_clip_like(request, clip_id: str):
    """Toggles a heart like on a clip."""
    return {
        "status": "ok",
        "clip_id": clip_id,
        "is_liked": True,
    }


@interactions_router.get("/clips/{clip_id}/comments", response=list[CommentOutput])
def list_clip_comments(request, clip_id: str):
    """Returns comments for a clip with the speaker's pinned reflection first."""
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
def create_clip_comment(request, clip_id: str, payload: CreateCommentInput):
    """Validates respectful discourse (profanity filter) and posts a new comment."""
    if contains_profanity(payload.text):
        raise HttpError(400, "Please keep discourse respectful and beneficial.")

    return CommentOutput(
        id=str(uuid.uuid4()),
        author="Brother Tariq Al-Hashimi",
        avatar="https://lh3.googleusercontent.com/aida-public/AB6AXuCPYoKOKjG5dXlYYIr9sS6TQKSgFzdvaVx6MFKwKvD7g86Eo_ruS3W6OkcmEQYDqRWXJHMq3k9SjuB2YacENIJD6ugSRn0vNexCipfHHexs6JbyCYoSU0s3qcbZvxkEL9edtG9qy3KDbQf3yJAwOL9FhqcQl8ppQIXKJVNFmMbhw8Ckv7JjT2v_FGiCHsYD5bPfZql03b6AvOvl1bkV0trJgljdBohVT4cq3WH7kCs",
        time_ago="Just now",
        text=payload.text.strip(),
        likes=1,
        is_liked=True,
    )


@interactions_router.post("/comments/{comment_id}/report")
def report_comment(request, comment_id: str):
    """Flags a comment for sanctuary moderation review."""
    return {
        "status": "reported",
        "comment_id": comment_id,
        "message": "Report received. Our moderation team will review.",
    }


@saved_router.get("")
@saved_router.get("/")
def list_saved_and_collections(request, filter_category: str = "all"):
    """Returns the user's Next Reflection Reminder, Collections carousel, and Saved Reels grid."""
    return {
        "filter_category": filter_category,
        "total_items": 61,
        "next_reflection_reminder": {
            "title": "Fajr Reflection • 05:45 AM",
            "active": True,
        },
    }


@saved_router.post("/collections")
def create_collection(request, payload: CreateCollectionInput):
    """Creates a new private collection folder in /saved."""
    return {
        "status": "created",
        "id": str(uuid.uuid4()),
        "title": payload.title,
        "is_private": True,
        "clips_count": 1,
    }
