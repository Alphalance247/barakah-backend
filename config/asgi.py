"""
ASGI config for Barakah backend with native WebSocket support (`/ws/interactions/`).
Handles both standard HTTP requests and real-time WebSocket connections without external dependencies.
"""
import asyncio
import json
import os
from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.local")
django_asgi_app = get_asgi_application()

from apps.common.realtime import (  # noqa: E402
    get_events_since,
    subscribe_async_queue,
    unsubscribe_async_queue,
)


async def websocket_interactions_handler(scope, receive, send):
    """Native ASGI WebSocket handler for `ws://.../ws/interactions/`."""
    event = await receive()
    if event["type"] != "websocket.connect":
        return

    await send({"type": "websocket.accept"})
    latest_seq, _ = get_events_since(0)
    await send(
        {
            "type": "websocket.send",
            "text": json.dumps(
                {
                    "type": "connected",
                    "seq": latest_seq,
                    "service": "barakah-realtime-ws",
                }
            ),
        }
    )

    queue = subscribe_async_queue()
    try:
        while True:
            recv_task = asyncio.create_task(receive())
            queue_task = asyncio.create_task(queue.get())
            done, pending = await asyncio.wait(
                [recv_task, queue_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()

            if recv_task in done:
                msg = recv_task.result()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg["type"] == "websocket.receive" and msg.get("text"):
                    await send(
                        {
                            "type": "websocket.send",
                            "text": json.dumps({"type": "pong"}),
                        }
                    )

            if queue_task in done:
                realtime_event = queue_task.result()
                await send(
                    {
                        "type": "websocket.send",
                        "text": json.dumps(realtime_event),
                    }
                )
    finally:
        unsubscribe_async_queue(queue)


async def application(scope, receive, send):
    if scope["type"] == "websocket" and scope.get("path", "").startswith(
        "/ws/interactions"
    ):
        await websocket_interactions_handler(scope, receive, send)
        return
    await django_asgi_app(scope, receive, send)
