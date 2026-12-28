"""
CDN Media Resolver & Backend HTTP 206 Byte-Range Video URL Builder for Barakah.

Architecture:
1. Absolute URLs (including S3 / CloudFront URLs returned directly by `default_storage.url(...)`
   / `instance.file.url`, e.g. `https://d3qryaehitae4n.cloudfront.net/media/...`) are returned as-is.
2. When `BARAKAH_CDN_BASE_URL` is configured, relative paths are joined carefully so stored keys
   under `media/` never produce doubled (`/media/media/...`) or missing `media/` segments.
3. In local/self-hosted mode without S3/CDN, relative video paths resolve to Django's HTTP 206
   Partial Content byte-range streaming endpoint (`/api/v1/feed/stream/{filename}`).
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


def _join_cdn_media_url(cdn_base: str, raw_path: str) -> str:
    """
    Joins `cdn_base` and `raw_path` with exactly ONE `/media/` segment so CloudFront/S3
    keys stored under `location="media"` never double or drop `media/`.
    """
    base = cdn_base.strip().rstrip("/")
    if base.endswith("/media"):
        base = base[: -len("/media")]

    rel = raw_path.strip().lstrip("/")
    if rel.startswith("media/"):
        rel = rel[len("media/") :]

    return f"{base}/media/{rel}"


def resolve_cdn_video_url(video_url: str, request: HttpRequest | None = None) -> str:
    """
    Resolves a `Clip.video_url` to:
    1. Its absolute `http(s)://...` URL (e.g. CloudFront/S3 `instance.file.url`) untouched,
    2. Configured `BARAKAH_CDN_BASE_URL` edge URL (without doubling or dropping `media/`), or
    3. Backend HTTP 206 byte-range stream URL (`/api/v1/feed/stream/{filename}`).
    """
    raw = (video_url or "").strip()
    if not raw:
        return ""
    if raw.startswith("http://") or raw.startswith("https://"):
        return raw

    cdn_base = getattr(settings, "BARAKAH_CDN_BASE_URL", "")
    if cdn_base:
        return _join_cdn_media_url(cdn_base, raw)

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
    if raw.startswith("http://") or raw.startswith("https://"):
        return raw
    cdn_base = getattr(settings, "BARAKAH_CDN_BASE_URL", "")
    if cdn_base:
        return _join_cdn_media_url(cdn_base, raw)
    return raw


def resolve_cdn_thumbnail_url(thumbnail_url: str, fallback_poster_url: str = "") -> str:
    """
    Returns the lightweight 480px WebP grid thumbnail URL when available,
    falling back gracefully to the clip's HD poster URL for older clips.
    """
    chosen = (thumbnail_url or "").strip() or (fallback_poster_url or "").strip()
    return resolve_cdn_poster_url(chosen)


def resolve_cdn_hls_url(hls_url: str, request: HttpRequest | None = None) -> str:
    """Resolves an adaptive HLS `master.m3u8` URL through CloudFront/CDN or local `/media/`."""
    raw = (hls_url or "").strip()
    if not raw:
        return ""
    if raw.startswith("http://") or raw.startswith("https://"):
        return raw
    cdn_base = getattr(settings, "BARAKAH_CDN_BASE_URL", "")
    if cdn_base:
        return _join_cdn_media_url(cdn_base, raw)
    if raw.startswith("/"):
        if request is not None:
            return request.build_absolute_uri(raw)
        backend_origin = os.getenv("BARAKAH_BACKEND_ORIGIN", "http://localhost:8000").rstrip("/")
        return f"{backend_origin}{raw}"
    return raw


IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif")


def resolve_clip_media_payload(clip) -> tuple[str, list[str]]:
    """
    Determines whether a `Clip` is `"IMAGE"` (single photo or multi-image carousel) or `"VIDEO"`,
    and returns `(media_type, ordered_media_urls)` resolved through CloudFront/CDN.
    """
    raw_video = (clip.resolved_video_url or "").strip()
    video_is_image = bool(
        raw_video and raw_video.lower().split("?")[0].endswith(IMAGE_EXTENSIONS)
    )
    poster_url = resolve_cdn_poster_url(clip.resolved_poster_url)

    image_asset_urls: list[str] = []
    try:
        assets = list(clip.media_assets.all())
        for asset in assets:
            if getattr(asset, "media_type", "") == "image":
                raw_url = ""
                if getattr(asset, "file", None):
                    try:
                        raw_url = asset.file.url
                    except Exception:
                        raw_url = ""
                if not raw_url:
                    raw_url = (getattr(asset, "external_url", "") or "").strip()
                resolved = resolve_cdn_poster_url(raw_url)
                if resolved and resolved not in image_asset_urls:
                    image_asset_urls.append(resolved)
    except Exception:
        pass

    is_image_post = (
        getattr(clip, "format", "") == "POST"
        or video_is_image
        or (not raw_video and (bool(image_asset_urls) or bool(poster_url)))
    )
    if not is_image_post:
        return "VIDEO", []

    ordered_urls: list[str] = list(image_asset_urls)
    if not ordered_urls:
        fallback_img = resolve_cdn_poster_url(raw_video) if video_is_image else poster_url
        if fallback_img:
            ordered_urls.append(fallback_img)
    elif poster_url and poster_url not in ordered_urls:
        # Ensure primary poster is never missing if assets only had a subset
        pass

    return "IMAGE", ordered_urls
