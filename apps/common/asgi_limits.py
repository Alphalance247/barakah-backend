"""
Request body size limits, enforced before Django reads (and spools to disk) the
body, so an anonymous caller cannot fill the disk with an oversized upload.
"""
import json

from django.conf import settings

from apps.common.validators import MAX_AVATAR_FILE_BYTES, MAX_UPLOAD_FILE_BYTES

MULTIPART_OVERHEAD_BYTES = 1024 * 1024
DEFAULT_BODY_LIMIT_BYTES = 2 * 1024 * 1024


def max_body_bytes(path: str) -> int:
    if path.startswith("/api/v1/content/upload-media") or path.startswith(
        f"/{settings.DJANGO_ADMIN_PATH}"
    ):
        return MAX_UPLOAD_FILE_BYTES + MULTIPART_OVERHEAD_BYTES
    if path.startswith("/api/v1/profiles/me/avatar"):
        return MAX_AVATAR_FILE_BYTES + MULTIPART_OVERHEAD_BYTES
    return DEFAULT_BODY_LIMIT_BYTES


class _BodyTooLarge(Exception):
    pass


async def _send_too_large(send) -> None:
    body = json.dumps(
        {
            "status": "error",
            "code": "REQUEST_TOO_LARGE",
            "message": "That request is too large.",
            "field_errors": {},
        }
    ).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


def limit_request_body(app):
    async def wrapped(scope, receive, send):
        if scope["type"] != "http":
            return await app(scope, receive, send)

        limit = max_body_bytes(scope.get("path", ""))
        for name, value in scope.get("headers") or []:
            if name.lower() == b"content-length":
                if value.isdigit() and int(value) > limit:
                    return await _send_too_large(send)

        received = 0

        async def counting_receive():
            # Covers chunked requests, which carry no Content-Length
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body") or b"")
                if received > limit:
                    raise _BodyTooLarge
            return message

        try:
            await app(scope, counting_receive, send)
        except _BodyTooLarge:
            await _send_too_large(send)

    return wrapped
