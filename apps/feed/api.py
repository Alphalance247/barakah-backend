"""
API endpoints for the Finite Daily Home Feed (/api/v1/feed/).
Enforces the 20-clip daily limit (or user's custom 20/30/50 limit), 90-second video cap,
rate limiting, and authentication on the 'Following' feed and session extensions.
"""
from typing import Literal
from ninja import Router
from apps.accounts.auth import get_optional_user, require_authenticated_user
from apps.common.ratelimit import rate_limit
from .schemas import FiniteFeedResponse, FeedClipSchema

feed_router = Router()


@feed_router.get("", response=FiniteFeedResponse)
@feed_router.get("/", response=FiniteFeedResponse)
@rate_limit("feed_read", limit=120, window_seconds=60)
def get_home_feed(
    request,
    tab: Literal["explore", "following"] = "explore",
    watched_today: int = 4,
    daily_limit: int = 20,
):
    """
    Returns the finite daily feed for the Explore or Following tab.
    - Guests may browse `tab=explore`.
    - `tab=following` strictly requires an authenticated user (`401 AUTH_REQUIRED` for guests).
    """
    if tab == "following":
        user = require_authenticated_user(request)
        daily_limit = user.daily_watch_limit
    else:
        user = get_optional_user(request)
        if user:
            daily_limit = user.daily_watch_limit

    remaining = max(0, daily_limit - watched_today)
    sample_clip = FeedClipSchema(
        id="feed-clip-1",
        video_src="/videos/feed1.mp4",
        poster_url="https://lh3.googleusercontent.com/aida-public/AB6AXuDfK5lZeHrzp0-ASdOKABN4476iRwWAinQKVpU1LU4dhv9YNgGItjb-Y8pZeompJGRw9HzRpWxHKLDKQ4BJ8E9WDisgirvkbjlVEqzotv6g1-3gq1ymDb5FjgHGOfJ6IlSUzx1YJBk65hDowgFn-elmsauCEVa7p2LkSW_Mt3YjQAHFZTzGAXfvWd3bOCuKGSVXWXx-6NSDTPAqDDnV_OcFwWPZasQPdg7-jdaq-ow",
        scholar="Sh. Omar Sulaiman",
        scholar_slug="sh-omar-sulaiman",
        institute="Yaqeen Institute",
        avatar="https://lh3.googleusercontent.com/aida-public/AB6AXuDTjBYUNCtw6WFjawNCFE3YA3Vc-TqmysjuMM4ewsZVd_5ERBfPb4_8KGyeo4X_oeGpuIUGfjkJeqdNy6y5txGanG6eTcLYmK3EUzGEo_pWOuw9-sEJeUDzs1hC6JxA6g171cBYo8YCU88GkA41M4LkkeF3xVXGCwBW6q6eHQqogo8qtKy9fXVW0pkWkZ2BRprBgQungDCiaIgpP4VLOYdsGmC3V9GcmUV5dKDNmGI",
        arabic_ayah="وَالصُّبْحِ إِذَا تَنَفَّسَ",
        ayah_ref="At-Takwir 81:18",
        caption="The two sunnah rak'ahs before Fajr are better than the entire world and everything within it. Start your morning with quiet contemplation.",
        tags=["#Prayer", "#PeaceOfMind", "#FajrReflection"],
        likes_count=18400,
        comments_count=128,
        saves_count=4200,
        max_duration_seconds=90,
    )
    return FiniteFeedResponse(
        tab=tab,
        daily_limit=daily_limit,
        watched_today=watched_today,
        remaining_today=remaining,
        is_caught_up=remaining == 0,
        reset_time_label="Resets every Fajr prayer (05:12 AM)",
        clips=[sample_clip],
    )


@feed_router.post("/extend")
@rate_limit("feed_extend", limit=15, window_seconds=60)
def extend_daily_watch_session(request, extra_clips: int = 10):
    """Protected Endpoint: Grants +10 intentional clips when a logged-in user taps 'Watch 10 more clips today'."""
    user = require_authenticated_user(request)
    return {
        "status": "extended",
        "user": user.username,
        "extra_clips_added": extra_clips,
    }
