"""
ASGI config for Barakah backend with authenticated native WebSocket support (`/ws/interactions/`).
Defaults to `config.settings.production` (fail-safe); local dev sets `DJANGO_SETTINGS_MODULE=config.settings.local`
in `.env` or the shell.
"""
import asyncio
from http.cookies import SimpleCookie
import json
import logging
import os
from pathlib import Path
from urllib.parse import parse_qs
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.production")

from django.conf import settings  # noqa: E402
from django.contrib.staticfiles.handlers import ASGIStaticFilesHandler  # noqa: E402
from django.core.asgi import get_asgi_application  # noqa: E402
from django.db import close_old_connections  # noqa: E402

logger = logging.getLogger("apps.realtime.ws")

_raw_asgi_app = get_asgi_application()
django_asgi_app = (
    ASGIStaticFilesHandler(_raw_asgi_app) if settings.DEBUG else _raw_asgi_app
)

from apps.accounts.auth import (  # noqa: E402
    decode_user_from_token,
    verify_ws_ticket_stateless,
)
from apps.common import background  # noqa: E402
from apps.common.asgi_limits import limit_request_body  # noqa: E402
from apps.moderation.recovery import recover_interrupted_jobs  # noqa: E402
from apps.common.realtime import (  # noqa: E402
    get_events_since,
    subscribe_async_queue,
    unsubscribe_async_queue,
)


def _extract_ws_credentials(scope) -> tuple[str, str]:
    """Returns `(ws_ticket, session_token)` from query string, cookies, or Authorization header."""
    ticket = ""
    raw_qs = scope.get("query_string") or b""
    if raw_qs:
        try:
            params = parse_qs(raw_qs.decode("latin1"))
            ticket_vals = params.get("ticket")
            if ticket_vals and ticket_vals[0]:
                ticket = ticket_vals[0].strip()
        except Exception:
            pass

    headers = {
        k.decode("latin1").lower(): v.decode("latin1")
        for k, v in (scope.get("headers") or [])
    }
    cookie_header = headers.get("cookie", "")
    if cookie_header:
        jar = SimpleCookie()
        try:
            jar.load(cookie_header)
            if "barakah_http_token" in jar and jar["barakah_http_token"].value:
                return ticket, jar["barakah_http_token"].value.strip()
        except Exception:
            pass

    auth_header = headers.get("authorization", "")
    if auth_header.startswith("Bearer "):
        return ticket, auth_header.removeprefix("Bearer ").strip()

    return ticket, ""


def _decode_token_with_clean_db(token: str):
    """Safely closes stale DB connections before/after resolving a cookie/Bearer JWT in a worker thread."""
    close_old_connections()
    try:
        return decode_user_from_token(token)
    finally:
        close_old_connections()


async def websocket_interactions_handler(scope, receive, send):
    """Authenticated native ASGI WebSocket handler for `ws://.../ws/interactions/`."""
    event = await receive()
    if event["type"] != "websocket.connect":
        return

    ticket, token = _extract_ws_credentials(scope)
    authenticated_user_id: str | None = None

    if ticket:
        authenticated_user_id = verify_ws_ticket_stateless(ticket)

    if not authenticated_user_id and token:
        try:
            user = await asyncio.to_thread(_decode_token_with_clean_db, token)
            if user and user.is_email_verified:
                authenticated_user_id = str(user.id)
        except Exception:
            logger.exception("WebSocket cookie/bearer token DB lookup failed")

    if not authenticated_user_id:
        logger.warning(
            "WebSocket rejected (4401): has_ticket=%s has_token=%s path=%s",
            bool(ticket),
            bool(token),
            scope.get("path", ""),
        )
        await send({"type": "websocket.close", "code": 4401})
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

    subscription = subscribe_async_queue()
    _, queue = subscription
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
                try:
                    await task
                except asyncio.CancelledError:
                    pass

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
    except asyncio.CancelledError:
        pass
    finally:
        unsubscribe_async_queue(subscription)


async def _lifespan(receive, send):
    while True:
        message = await receive()
        if message["type"] == "lifespan.startup":
            background.submit("media", recover_interrupted_jobs)
            await send({"type": "lifespan.startup.complete"})
        elif message["type"] == "lifespan.shutdown":
            await send({"type": "lifespan.shutdown.complete"})
            return


limited_django_app = limit_request_body(django_asgi_app)


async def application(scope, receive, send):
    if scope["type"] == "lifespan":
        await _lifespan(receive, send)
        return
    if scope["type"] == "websocket" and scope.get("path", "").startswith(
        "/ws/interactions"
    ):
        await websocket_interactions_handler(scope, receive, send)
        return
    await limited_django_app(scope, receive, send)
