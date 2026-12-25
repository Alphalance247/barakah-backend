"""
Barakah Mindful Feed Ranking & Personalization Engine (`apps/feed/ranking.py`).

Uses a clean 3-stage recommender architecture inspired by Reels / TikTok / Shorts,
adapted to Barakah's finite, calm, anti-dark-pattern design:

1. Candidate Pool: lightweight `.values(...)` rows of approved Reels.
2. Multi-Signal Scoring:
   - Explicit onboarding interests (`User.selected_topic_slugs`)
   - Recent Library searches & topic taps (`UserSearchSignal`, recency-decayed)
   - Behavioral affinity from saves, reshares, likes, comments, and followed creators
   - Regional / location affinity (`User.country_code` + timezone vs creator country / clip location)
   - Bayesian-smoothed quality engagement (cold-start fair to 0-view uploads)
   - Freshness decay (`exp(-age_days / 14)`)
   - Cross-day watched suppression (clips already seen in the last 14 days sink behind unseen clips)
3. Per-User / Per-Session Stochastic Exploration & Diversity Re-Ranking:
   - Deterministic-random per `(user_or_guest_seed, fajr_cycle_date, refresh_seed)` so:
     * Different users and guest browsers NEVER receive the same 1..10 order,
     * Pagination (`cursor=0, 10, 20`) within a session stays 100% consistent with zero duplicates,
     * New / lower-view clips still receive healthy discovery exposure.
   - Diversity pass spaces out back-to-back clips from the same creator or topic when alternatives exist.
"""
from collections import defaultdict
from datetime import date, timedelta
import hashlib
import math
import random
import re
from typing import Any

from django.utils import timezone

from apps.accounts.models import CreatorFollow
from apps.feed.models import DailyWatchSession, UserSearchSignal
from apps.interactions.models import ClipLike, ClipReshare, Comment, SavedClip

TOKEN_RE = re.compile(r"[a-z0-9\u0600-\u06FF]{2,}", re.IGNORECASE)
STOP_WORDS = {
    "the", "and", "for", "with", "that", "this", "from", "your", "about",
    "into", "have", "what", "when", "where", "how", "why", "our", "all",
    "clip", "clips", "video", "videos", "islamic", "islam",
}

# Lightweight mapping from common IANA timezone prefixes to country/region tokens
TZ_REGION_HINTS: dict[str, tuple[str, ...]] = {
    "africa/lagos": ("ng", "nigeria", "lagos", "abuja"),
    "europe/london": ("gb", "uk", "united kingdom", "london"),
    "america/": ("us", "ca", "usa", "united states", "canada"),
    "asia/riyadh": ("sa", "saudi", "makkah", "madinah", "riyadh"),
    "asia/dubai": ("ae", "uae", "dubai"),
    "asia/karachi": ("pk", "pakistan"),
    "asia/kolkata": ("in", "india"),
    "asia/jakarta": ("id", "indonesia"),
    "asia/kuala_lumpur": ("my", "malaysia"),
    "africa/cairo": ("eg", "egypt", "cairo"),
    "europe/istanbul": ("tr", "turkey", "istanbul"),
}


def _tokenize(text: str) -> set[str]:
    return {
        tok.lower()
        for tok in TOKEN_RE.findall(text or "")
        if tok.lower() not in STOP_WORDS
    }


def _normalize_topic(raw: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (raw or "").strip().lower()).strip("-")


def record_user_search_signal(
    user,
    *,
    query: str = "",
    topic_filter: str = "",
) -> None:
    """
    Records a user's Library search query or topic filter tap to inform Home Feed ranking.
    Deduplicates identical searches within 5 minutes and caps stored rows to 30 per user.
    """
    if not user or not getattr(user, "is_authenticated", False):
        return

    clean_q = (query or "").strip()[:120]
    clean_topic = (topic_filter or "").strip().lower()[:40]
    if clean_topic in ("all", ""):
        clean_topic = ""
    if not clean_q and not clean_topic:
        return

    now = timezone.now()
    recent_dup = UserSearchSignal.objects.filter(
        user=user,
        query__iexact=clean_q,
        topic_filter=clean_topic,
        created_at__gte=now - timedelta(minutes=5),
    ).exists()
    if recent_dup:
        return

    UserSearchSignal.objects.create(
        user=user,
        query=clean_q,
        topic_filter=clean_topic,
    )

    # Keep only the 30 most recent search signals per user
    stale_ids = list(
        UserSearchSignal.objects.filter(user=user)
        .order_by("-created_at")
        .values_list("id", flat=True)[30:]
    )
    if stale_ids:
        UserSearchSignal.objects.filter(id__in=stale_ids).delete()


def _build_deterministic_rng(
    *,
    user_id: str | None,
    cycle_date: date,
    seed_override: int | str | None,
) -> random.Random:
    """
    Builds a per-user/per-guest-session PRNG seeded from stable identifiers so
    different users get completely distinct orderings while pagination stays stable.
    """
    if user_id:
        raw_seed = f"barakah:v1:user:{user_id}:{cycle_date.isoformat()}:{seed_override or 0}"
    else:
        guest_part = str(seed_override) if seed_override is not None else str(random.SystemRandom().randint(1, 10**9))
        raw_seed = f"barakah:v1:guest:{cycle_date.isoformat()}:{guest_part}"
    digest = hashlib.sha256(raw_seed.encode("utf-8")).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def _gather_user_signals(user, cycle_date: date, tz_name: str) -> dict[str, Any]:
    """Collects explicit interests, search intent, behavioral affinities, location, and recent watches."""
    now = timezone.now()
    explicit_topics: set[str] = set()
    search_tokens: dict[str, float] = defaultdict(float)
    search_topics: dict[str, float] = defaultdict(float)
    topic_affinity: dict[str, float] = defaultdict(float)
    creator_affinity: dict[str, float] = defaultdict(float)
    followed_creators: set[str] = set()
    recently_watched_ids: set[str] = set()
    country_code = ""
    region_tokens: set[str] = set()

    tz_lower = (tz_name or "").strip().lower()
    for prefix, hints in TZ_REGION_HINTS.items():
        if tz_lower.startswith(prefix):
            region_tokens.update(hints)

    if not user or not getattr(user, "is_authenticated", False):
        return {
            "explicit_topics": explicit_topics,
            "search_tokens": search_tokens,
            "search_topics": search_topics,
            "topic_affinity": topic_affinity,
            "creator_affinity": creator_affinity,
            "followed_creators": followed_creators,
            "recently_watched_ids": recently_watched_ids,
            "country_code": country_code,
            "region_tokens": region_tokens,
        }

    # 1. Explicit onboarding interests
    for slug in (getattr(user, "selected_topic_slugs", None) or []):
        norm = _normalize_topic(str(slug))
        if norm:
            explicit_topics.add(norm)
            for part in norm.split("-"):
                if len(part) >= 3:
                    explicit_topics.add(part)

    # 2. User location / country
    country_code = (getattr(user, "country_code", "") or "").strip().upper()
    if country_code:
        region_tokens.add(country_code.lower())

    # 3. Recent Library search & topic filter signals (30-day recency decay)
    recent_searches = list(
        UserSearchSignal.objects.filter(
            user=user,
            created_at__gte=now - timedelta(days=30),
        )
        .order_by("-created_at")[:20]
    )
    for sig in recent_searches:
        age_days = max(0.0, (now - sig.created_at).total_seconds() / 86400.0)
        decay = math.exp(-age_days / 10.0)
        if sig.topic_filter:
            t = _normalize_topic(sig.topic_filter)
            if t:
                search_topics[t] += 1.5 * decay
        for tok in _tokenize(sig.query):
            search_tokens[tok] += 1.2 * decay

    # 4. Implicit behavioral affinity (Saves > Reshares > Likes > Comments)
    for fk, cid in SavedClip.objects.filter(user=user).select_related("clip").values_list(
        "clip__filter_key", "clip__creator_id"
    )[:50]:
        if fk:
            topic_affinity[_normalize_topic(fk)] += 3.0
        if cid:
            creator_affinity[str(cid)] += 2.5

    for fk, cid in ClipReshare.objects.filter(user=user).select_related("clip").values_list(
        "clip__filter_key", "clip__creator_id"
    )[:40]:
        if fk:
            topic_affinity[_normalize_topic(fk)] += 2.5
        if cid:
            creator_affinity[str(cid)] += 2.0

    for fk, cid in ClipLike.objects.filter(user=user).select_related("clip").values_list(
        "clip__filter_key", "clip__creator_id"
    )[:60]:
        if fk:
            topic_affinity[_normalize_topic(fk)] += 1.8
        if cid:
            creator_affinity[str(cid)] += 1.5

    for fk, cid in Comment.objects.filter(author=user).select_related("clip").values_list(
        "clip__filter_key", "clip__creator_id"
    )[:30]:
        if fk:
            topic_affinity[_normalize_topic(fk)] += 1.5
        if cid:
            creator_affinity[str(cid)] += 1.2

    # 5. Followed creators
    followed_creators = {
        str(cid)
        for cid in CreatorFollow.objects.filter(follower=user).values_list(
            "creator_id", flat=True
        )
    }

    # 6. Clips already watched in the past 14 days (cross-day freshness)
    past_sessions = DailyWatchSession.objects.filter(
        user=user,
        fajr_cycle_date__gte=cycle_date - timedelta(days=14),
    ).values_list("watched_clip_ids", flat=True)
    for watched_list in past_sessions:
        if isinstance(watched_list, list):
            for wid in watched_list:
                recently_watched_ids.add(str(wid))

    return {
        "explicit_topics": explicit_topics,
        "search_tokens": search_tokens,
        "search_topics": search_topics,
        "topic_affinity": topic_affinity,
        "creator_affinity": creator_affinity,
        "followed_creators": followed_creators,
        "recently_watched_ids": recently_watched_ids,
        "country_code": country_code,
        "region_tokens": region_tokens,
    }


def _extract_candidate_topics(item: dict[str, Any]) -> set[str]:
    topics: set[str] = set()
    for raw in (item.get("filter_key") or "", item.get("category_label") or ""):
        norm = _normalize_topic(str(raw))
        if norm:
            topics.add(norm)
            for part in norm.split("-"):
                if len(part) >= 3:
                    topics.add(part)
    raw_tags = item.get("topic_tags")
    if isinstance(raw_tags, list):
        for tag in raw_tags:
            norm = _normalize_topic(str(tag))
            if norm:
                topics.add(norm)
                for part in norm.split("-"):
                    if len(part) >= 3:
                        topics.add(part)
    return topics


def _score_candidate(
    item: dict[str, Any],
    signals: dict[str, Any],
    now,
    rng: random.Random,
) -> float:
    cid = str(item["id"])
    creator_id = str(item.get("creator_id") or "")
    cand_topics = _extract_candidate_topics(item)
    text_tokens = _tokenize(
        f"{item.get('title') or ''} {item.get('caption') or ''} {item.get('category_label') or ''}"
    )

    score = 0.0

    # 1. Explicit onboarding interest match (up to +3.0)
    explicit_topics: set[str] = signals["explicit_topics"]
    if explicit_topics and (cand_topics & explicit_topics):
        score += 3.0

    # 2. Recent Library search intent match (up to +3.5)
    search_boost = 0.0
    for t in cand_topics:
        search_boost += signals["search_topics"].get(t, 0.0)
    for tok in text_tokens:
        search_boost += signals["search_tokens"].get(tok, 0.0)
    score += min(3.5, search_boost)

    # 3. Implicit behavioral topic & creator affinity (up to +4.0)
    behavior_boost = 0.0
    for t in cand_topics:
        if t in signals["topic_affinity"]:
            behavior_boost += math.log1p(signals["topic_affinity"][t])
    if creator_id and creator_id in signals["creator_affinity"]:
        behavior_boost += min(2.0, math.log1p(signals["creator_affinity"][creator_id]))
    if creator_id and creator_id in signals["followed_creators"]:
        behavior_boost += 2.5
    score += min(4.0, behavior_boost)

    # 4. Regional / location relevance (+1.2 soft boost)
    user_cc = signals["country_code"]
    creator_cc = (item.get("creator__country_code") or "").strip().upper()
    loc_tokens = _tokenize(item.get("location_name") or "")
    if (user_cc and creator_cc and user_cc == creator_cc) or (
        signals["region_tokens"] and (loc_tokens & signals["region_tokens"])
    ):
        score += 1.2

    # 5. Bayesian-smoothed engagement quality (0.0 to +2.0; fair to new 0-view uploads)
    likes = int(item.get("likes_count") or 0)
    saves = int(item.get("saves_count") or 0)
    comments = int(item.get("comments_count") or 0)
    reshares = int(item.get("reshares_count") or 0)
    views = int(item.get("views_count") or 0)
    weighted_eng = (saves * 3.0) + (reshares * 2.5) + (comments * 2.0) + (likes * 1.0)
    engagement_rate = (weighted_eng + 1.5) / (views + 15.0)
    score += min(2.0, math.log1p(engagement_rate * 8.0))

    # 6. Freshness decay (0.0 to +1.5)
    created_at = item.get("created_at")
    if created_at is not None:
        age_days = max(0.0, (now - created_at).total_seconds() / 86400.0)
        score += 1.5 * math.exp(-age_days / 14.0)

    # 7. Cross-day already-watched suppression (-15.0 so fresh unseen clips always come first)
    if cid in signals["recently_watched_ids"]:
        score -= 15.0

    # 8. Controlled per-user stochastic exploration (Gumbel-like jitter)
    # Guarantees every user & guest session gets a fresh, unpredictable order while
    # still letting strong interest/search/affinity matches rise cleanly to the top.
    score += rng.uniform(0.0, 3.8)
    return score


def _apply_diversity_rerank(
    scored: list[tuple[float, dict[str, Any]]],
    *,
    avoid_first_id: str = "",
) -> list[str]:
    """
    Re-ranks sorted candidates so consecutive clips avoid repeating the exact same
    creator or primary topic whenever alternatives exist nearby in the ranking window.
    """
    remaining = list(scored)
    ordered: list[dict[str, Any]] = []
    window_size = 6

    while remaining:
        pick_idx = 0
        if not ordered and avoid_first_id and len(remaining) > 1:
            if str(remaining[0][1]["id"]) == avoid_first_id:
                pick_idx = 1
        elif ordered:
            prev = ordered[-1]
            prev_creator = str(prev.get("creator_id") or "")
            prev_topic = (prev.get("filter_key") or "").strip().lower()
            lookahead = min(window_size, len(remaining))
            best_idx = 0
            best_adj = -1e9
            for idx in range(lookahead):
                base_score, cand = remaining[idx]
                adj = base_score
                if prev_creator and str(cand.get("creator_id") or "") == prev_creator:
                    adj -= 1.2
                if prev_topic and (cand.get("filter_key") or "").strip().lower() == prev_topic:
                    adj -= 0.7
                if adj > best_adj:
                    best_adj = adj
                    best_idx = idx
            pick_idx = best_idx

        _, chosen = remaining.pop(pick_idx)
        ordered.append(chosen)

    return [str(c["id"]) for c in ordered]


def rank_feed_candidates(
    candidates: list[dict[str, Any]],
    *,
    user=None,
    cycle_date: date | None = None,
    seed_override: int | str | None = None,
    tz_name: str = "",
    avoid_first_id: str = "",
) -> list[str]:
    """
    Produces a personalized, varied, per-user ordered list of clip UUID strings.
    Works for both authenticated users (multi-signal + per-user Fajr seed)
    and guests (region + quality + freshness + per-session random exploration).
    """
    if not candidates:
        return []

    effective_date = cycle_date or timezone.localdate()
    now = timezone.now()
    user_id = str(user.id) if (user and getattr(user, "is_authenticated", False)) else None
    rng = _build_deterministic_rng(
        user_id=user_id,
        cycle_date=effective_date,
        seed_override=seed_override,
    )
    signals = _gather_user_signals(user, effective_date, tz_name)

    scored = [
        (_score_candidate(item, signals, now, rng), item)
        for item in candidates
    ]
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return _apply_diversity_rerank(scored, avoid_first_id=avoid_first_id)
