"""
Real-Time Interaction Pub/Sub Broker for Barakah.

Supports both:
1. Native ASGI WebSockets (`ws://localhost:8000/ws/interactions/`) via `config/asgi.py`.
2. Instant HTTP Event-Stream / Long-Poll synchronization (`GET /api/v1/interactions/realtime`)
   so real-time Likes, Bookmarks, Re-shares, and Tadabbur Comments broadcast across tabs/clients
   even when running standard `manage.py runserver`.
"""
import asyncio
import time
from collections import deque
from typing import Any

# Thread-safe / process-local ring buffer of recent real-time interaction events
_RECENT_EVENTS: deque[dict[str, Any]] = deque(maxlen=250)
_EVENT_SEQ = 0
_ASYNC_SUBSCRIBERS: set[asyncio.Queue] = set()


def publish_realtime_event(
    event_type: str,
    clip_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """
    Publishes a real-time interaction event (e.g., `clip_liked`, `clip_saved`,
    `clip_reshared`, `comment_created`, `comment_liked`) to all connected WebSocket
    and HTTP stream subscribers.
    """
    global _EVENT_SEQ
    _EVENT_SEQ += 1
    event = {
        "seq": _EVENT_SEQ,
        "type": event_type,
        "clip_id": str(clip_id),
        "timestamp": time.time(),
        "payload": payload,
    }
    _RECENT_EVENTS.append(event)

    for q in list(_ASYNC_SUBSCRIBERS):
        try:
            q.put_nowait(event)
        except Exception:
            _ASYNC_SUBSCRIBERS.discard(q)

    return event


def get_events_since(since_seq: int, clip_id: str | None = None) -> tuple[int, list[dict[str, Any]]]:
    """Returns `(latest_seq, events)` with `seq > since_seq`."""
    events = [
        ev
        for ev in list(_RECENT_EVENTS)
        if ev["seq"] > since_seq and (not clip_id or ev["clip_id"] == str(clip_id))
    ]
    return _EVENT_SEQ, events


def subscribe_async_queue() -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue(maxsize=100)
    _ASYNC_SUBSCRIBERS.add(q)
    return q


def unsubscribe_async_queue(q: asyncio.Queue) -> None:
    _ASYNC_SUBSCRIBERS.discard(q)
