"""
CDN Media Resolver & Backend HTTP 206 Byte-Range Video URL Builder for Barakah.

Architecture:
1. When `BARAKAH_CDN_BASE_URL` (e.g. Cloudflare R2 / CloudFront / BunnyCDN) is configured in `.env`,
   all relative media paths are rewritten to the global CDN edge URL (`https://cdn.barakah.app/...`).
2. When `BARAKAH_CDN_BASE_URL` is unset (local/self-hosted mode), video filenames stored in `Clip.video_url`
   resolve directly to Django's HTTP 206 Partial Content byte-range streaming endpoint
   (`http://localhost:8000/api/v1/feed/stream/{filename}`) backed by `MEDIA_ROOT/videos/`,
   never falling back to Next.js `public/videos/` static seed files.
"""
import os
from django.conf import settings
from django.http import HttpRequest


def extract_video_filename(video_url: str) -> str:
    """Extracts the safe `.mp4`/`.webm`/`.mov` filename from a stored path or URL."""
    clean = (video_url or "").strip()
    if not clean:
        return ""
    basename = os.path.basename(clean.split("?")[0])
    return basename


def resolve_cdn_video_url(video_url: str, request: HttpRequest | None = None) -> str:
    """
    Resolves a `Clip.video_url` to either:
    1. External `https://...` URL if already absolute,
    2. Configured `BARAKAH_CDN_BASE_URL` edge URL, or
    3. Backend HTTP 206 byte-range stream URL (`/api/v1/feed/stream/{filename}`).
    Returns `""` if the clip has no video URL (never fabricates a fallback asset).
    """
    raw = (video_url or "").strip()
    if not raw:
        return ""
    if raw.startswith("http://") or raw.startswith("https://"):
        return raw

    cdn_base = getattr(settings, "BARAKAH_CDN_BASE_URL", "")
    if cdn_base:
        normalized = raw if raw.startswith("/") else f"/{raw}"
        return f"{cdn_base}{normalized}"

    filename = extract_video_filename(raw)
    if not filename:
        return ""

    stream_path = f"/api/v1/feed/stream/{filename}"
    if request is not None:
        return request.build_absolute_uri(stream_path)

    backend_origin = os.getenv("BARAKAH_BACKEND_ORIGIN", "http://localhost:8000").rstrip("/")
    return f"{backend_origin}{stream_path}"


def resolve_cdn_poster_url(poster_url: str) -> str:
    """Resolves a poster/thumbnail URL through the configured CDN edge if relative."""
    raw = (poster_url or "").strip()
    if not raw:
        return ""
    cdn_base = getattr(settings, "BARAKAH_CDN_BASE_URL", "")
    if cdn_base and raw.startswith("/"):
        return f"{cdn_base}{raw}"
    return raw
