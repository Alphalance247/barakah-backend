"""
Real-Time Interaction Pub/Sub Broker for Barakah.

Supports:
- Multi-process fan-out via Redis Pub/Sub whenever `REDIS_URL` is configured (production).
- Thread-safe local in-process fan-out onto native `asyncio` WebSocket queues via
  `loop.call_soon_threadsafe` when `REDIS_URL` is unset (local development).
"""
import asyncio
import json
import logging
import os
import threading
import time
from collections import deque
from typing import Any

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
_RECENT_EVENTS: deque[dict[str, Any]] = deque(maxlen=250)
_EVENT_SEQ = 0
_ASYNC_SUBSCRIBERS: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()
_REDIS_CHANNEL = "barakah:realtime:interactions"
_REDIS_LISTENER_STARTED = False


def _safe_put_nowait(q: asyncio.Queue, event: dict[str, Any]) -> None:
    try:
        if q.full():
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        q.put_nowait(event)
    except Exception:
        pass


def _dispatch_to_local_subscribers(event: dict[str, Any]) -> None:
    with _LOCK:
        _RECENT_EVENTS.append(event)
        subscribers = list(_ASYNC_SUBSCRIBERS)

    for loop, q in subscribers:
        try:
            if loop.is_closed():
                with _LOCK:
                    _ASYNC_SUBSCRIBERS.discard((loop, q))
                continue
            loop.call_soon_threadsafe(_safe_put_nowait, q, event)
        except Exception:
            with _LOCK:
                _ASYNC_SUBSCRIBERS.discard((loop, q))


def _ensure_redis_subscriber() -> None:
    global _REDIS_LISTENER_STARTED
    redis_url = os.getenv("REDIS_URL", "").strip()
    if not redis_url:
        return
    with _LOCK:
        if _REDIS_LISTENER_STARTED:
            return
        _REDIS_LISTENER_STARTED = True

    def _listen_loop():
        try:
            import redis  # type: ignore[import-untyped]
        except ImportError:
            logger.warning("REDIS_URL is set but `redis` package is not installed; falling back to local pub/sub.")
            return

        while True:
            try:
                client = redis.Redis.from_url(redis_url, decode_responses=True)
                pubsub = client.pubsub(ignore_subscribe_messages=True)
                pubsub.subscribe(_REDIS_CHANNEL)
                for message in pubsub.listen():
                    raw = message.get("data")
                    if not isinstance(raw, str):
                        continue
                    try:
                        event = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    _dispatch_to_local_subscribers(event)
            except Exception:
                logger.exception("Redis realtime subscriber disconnected; retrying in 3s")
                time.sleep(3)

    thread = threading.Thread(target=_listen_loop, name="barakah-redis-realtime", daemon=True)
    thread.start()


def publish_realtime_event(
    event_type: str,
    clip_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """
    Publishes a real-time interaction event (`clip_liked`, `clip_saved`, `clip_reshared`,
    `comment_created`, `comment_liked`, `comment_pinned`, `comment_deleted`) to all connected
    WebSocket clients across worker processes (via Redis when configured) or locally.
    """
    global _EVENT_SEQ
    with _LOCK:
        _EVENT_SEQ += 1
        event = {
            "seq": _EVENT_SEQ,
            "type": event_type,
            "clip_id": str(clip_id),
            "timestamp": time.time(),
            "payload": payload,
        }

    redis_url = os.getenv("REDIS_URL", "").strip()
    if redis_url:
        _ensure_redis_subscriber()
        try:
            import redis  # type: ignore[import-untyped]

            client = redis.Redis.from_url(redis_url, decode_responses=True)
            client.publish(_REDIS_CHANNEL, json.dumps(event))
            return event
        except Exception:
            logger.exception("Failed publishing realtime event to Redis; dispatching locally")

    _dispatch_to_local_subscribers(event)
    return event


def get_events_since(
    since_seq: int, clip_id: str | None = None
) -> tuple[int, list[dict[str, Any]]]:
    """Returns `(latest_seq, events)` with `seq > since_seq`."""
    with _LOCK:
        seq_snapshot = _EVENT_SEQ
        events = [
            ev
            for ev in _RECENT_EVENTS
            if ev["seq"] > since_seq
            and (not clip_id or ev["clip_id"] == str(clip_id))
        ]
    return seq_snapshot, events


def subscribe_async_queue() -> tuple[asyncio.AbstractEventLoop, asyncio.Queue]:
    _ensure_redis_subscriber()
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue(maxsize=150)
    with _LOCK:
        _ASYNC_SUBSCRIBERS.add((loop, q))
    return loop, q


def unsubscribe_async_queue(
    sub: tuple[asyncio.AbstractEventLoop, asyncio.Queue]
) -> None:
    with _LOCK:
        _ASYNC_SUBSCRIBERS.discard(sub)
