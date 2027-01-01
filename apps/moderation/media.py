"""
Media probing, EXIF stripping, SHA-256 hashing, and AI frame/audio preparation (§6.1, §8).
Uses `ffprobe`/`ffmpeg` when available on PATH for video probing, 180s trimming, frame sampling,
and silence-trimmed audio extraction; falls back gracefully when ffmpeg is not installed locally.
"""
from dataclasses import dataclass, field
import hashlib
import io
import json
import logging
import mimetypes
from pathlib import Path
import random
import shutil
import subprocess
import tempfile
from typing import Literal

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from PIL import Image, ImageOps

from apps.common import background
from apps.content.models import UploadedMedia
from apps.moderation.services import get_quarantine_storage, read_quarantine_bytes

# Ensure S3/CloudFront always receives exact MIME types for HLS manifests, TS segments, and WebP thumbnails
mimetypes.add_type("application/vnd.apple.mpegurl", ".m3u8")
mimetypes.add_type("video/mp2t", ".ts")
mimetypes.add_type("image/webp", ".webp")

logger = logging.getLogger(__name__)

MAX_IMAGE_SIDE_PX = 1920
IMAGE_JPEG_QUALITY = 88
VIDEO_NORMALIZE_CRF = 22
VIDEO_NORMALIZE_PRESET = "veryfast"
VIDEO_POSTER_MAX_SIDE_PX = 1080
GRID_THUMBNAIL_MAX_WIDTH_PX = 480
GRID_THUMBNAIL_WEBP_QUALITY = 80
HLS_SEGMENT_SECONDS = 2
AI_FRAME_MAX_SIDE_PX = 512
MAX_AI_FRAMES = 30
PHASH_DEDUP_BITS = 6
MAX_INLINE_VIDEO_FALLBACK_BYTES = 18 * 1024 * 1024  # 18 MB


@dataclass
class ProbeResult:
    ok: bool
    sha256: str = ""
    duration_ms: int | None = None
    width: int | None = None
    height: int | None = None
    error: str = ""


@dataclass
class PreparedMedia:
    kind: Literal["video", "image", "images"]
    sha256: str
    duration_ms: int | None = None
    frames: list[bytes] = field(default_factory=list)
    frame_timestamps_ms: list[int] = field(default_factory=list)
    frame_phashes: list[int] = field(default_factory=list)
    audio: bytes | None = None
    audio_missing: bool = False  # the video has an audio track we failed to extract
    fallback_video_bytes: bytes | None = None
    fallback_video_mime: str = "video/mp4"


def compute_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_dhash_64(img: Image.Image) -> int:
    """Computes a lightweight 64-bit difference hash (dHash) using Pillow only."""
    gray = img.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    pixels = list(gray.getdata())
    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if pixels[offset + col] > pixels[offset + col + 1] else 0)
    return bits


def hamming_distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def _resize_to_jpeg(img: Image.Image, max_side: int = AI_FRAME_MAX_SIDE_PX, quality: int = 80) -> bytes:
    rgb = ImageOps.exif_transpose(img).convert("RGB")
    rgb.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def _run_ffprobe(file_path: str) -> dict | None:
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        return None
    try:
        proc = subprocess.run(
            [
                ffprobe_bin,
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                file_path,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return None
        return json.loads(proc.stdout)
    except Exception:
        logger.warning("ffprobe failed on %s", file_path, exc_info=True)
        return None


def extract_video_poster_bytes(
    video_bytes: bytes,
    *,
    suffix: str = ".mp4",
    duration_ms: int | None = None,
) -> bytes | None:
    """
    Extracts a crisp HD JPEG poster frame from `video_bytes` using `ffmpeg`.
    Seeks slightly past 0.0s (15% in, clamped to 0.3s..3.0s) to skip black fade-in frames,
    caps the longest edge at 1080px, and returns optimized progressive JPEG bytes.
    """
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin or not video_bytes:
        return None

    seek_sec = 0.8
    if duration_ms and duration_ms > 0:
        dur_sec = duration_ms / 1000.0
        seek_sec = min(3.0, max(0.3, dur_sec * 0.15))
        if dur_sec < 1.0:
            seek_sec = 0.0

    with tempfile.TemporaryDirectory() as tmpdir:
        src_path = Path(tmpdir) / f"src{suffix or '.mp4'}"
        out_path = Path(tmpdir) / "poster.jpg"
        src_path.write_bytes(video_bytes)

        for try_seek in (seek_sec, 0.0):
            cmd = [
                ffmpeg_bin,
                "-y",
                "-ss",
                f"{try_seek:.2f}",
                "-i",
                str(src_path),
                "-frames:v",
                "1",
                "-vf",
                f"scale='min({VIDEO_POSTER_MAX_SIDE_PX},iw)':'min({VIDEO_POSTER_MAX_SIDE_PX},ih)':force_original_aspect_ratio=decrease",
                "-q:v",
                "3",
                str(out_path),
            ]
            try:
                res = subprocess.run(cmd, capture_output=True, timeout=30, check=False)
                if res.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
                    raw_jpg = out_path.read_bytes()
                    try:
                        with Image.open(io.BytesIO(raw_jpg)) as im:
                            rgb = im.convert("RGB")
                            buf = io.BytesIO()
                            rgb.save(buf, format="JPEG", quality=85, optimize=True, progressive=True)
                            return buf.getvalue()
                    except Exception:
                        return raw_jpg
            except Exception:
                logger.warning("ffmpeg poster extraction failed", exc_info=True)
                return None
    return None


def make_webp_thumbnail_bytes(
    image_bytes: bytes,
    *,
    max_width: int = GRID_THUMBNAIL_MAX_WIDTH_PX,
    quality: int = GRID_THUMBNAIL_WEBP_QUALITY,
) -> bytes | None:
    """
    Converts any poster/photo bytes into a lightweight (~15–30 KB) 480px WebP thumbnail
    for instant 60/120fps scrolling across Library, Saved, and Profile grids.
    """
    if not image_bytes:
        return None
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGB")
            elif img.mode == "RGBA":
                bg = Image.new("RGB", img.size, (15, 25, 22))
                bg.paste(img, mask=img.split()[-1])
                img = bg
            w, h = img.size
            if w > max_width:
                new_h = max(1, int(round(h * (max_width / float(w)))))
                img = img.resize((max_width, new_h), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="WEBP", quality=quality, method=4)
            data = buf.getvalue()
            return data if data else None
    except Exception:
        logger.warning("WebP thumbnail generation failed", exc_info=True)
        return None


def convert_image_bytes_to_jpeg(
    image_bytes: bytes,
    *,
    max_side: int = VIDEO_POSTER_MAX_SIDE_PX,
    square_size: int | None = None,
    quality: int = 86,
) -> bytes | None:
    """
    Converts any Pillow-supported image (JPEG, PNG, WebP, GIF, AVIF) into a clean
    baseline RGB JPEG so Open Graph image renderers (`next/og`) always decode it reliably.
    """
    if not image_bytes:
        return None
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode == "RGBA":
                bg = Image.new("RGB", img.size, (15, 25, 22))
                bg.paste(img, mask=img.split()[-1])
                img = bg
            elif img.mode != "RGB":
                img = img.convert("RGB")
            if square_size:
                img = ImageOps.fit(
                    img,
                    (square_size, square_size),
                    method=Image.Resampling.LANCZOS,
                )
            else:
                img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality, optimize=True)
            data = buf.getvalue()
            return data if data else None
    except Exception:
        logger.warning("JPEG conversion failed", exc_info=True)
        return None


def extract_video_poster_from_url(
    video_url: str,
    *,
    duration_seconds: int = 10,
    timeout_seconds: int = 12,
) -> bytes | None:
    """
    Fast on-demand JPEG frame capture using ffmpeg byte-range seeking directly against
    an HTTP/CloudFront URL (or local file path). Captures a crisp frame in ~0.5-1.5s.
    """
    ffmpeg_bin = shutil.which("ffmpeg")
    clean_url = (video_url or "").strip()
    if not ffmpeg_bin or not clean_url:
        return None

    seek_sec = min(2.0, max(0.3, (duration_seconds or 10) * 0.12))
    if duration_seconds and duration_seconds < 2:
        seek_sec = 0.0

    with tempfile.TemporaryDirectory(prefix="barakah_og_") as tmpdir:
        out_path = Path(tmpdir) / "poster.jpg"
        for try_seek in (seek_sec, 0.0):
            try:
                cmd = [
                    ffmpeg_bin,
                    "-y",
                    "-ss",
                    f"{try_seek:.2f}",
                    "-i",
                    clean_url,
                    "-frames:v",
                    "1",
                    "-vf",
                    (
                        f"scale='min({VIDEO_POSTER_MAX_SIDE_PX},iw)':"
                        f"'min({VIDEO_POSTER_MAX_SIDE_PX},ih)':"
                        "force_original_aspect_ratio=decrease"
                    ),
                    "-q:v",
                    "3",
                    str(out_path),
                ]
                res = subprocess.run(
                    cmd,
                    capture_output=True,
                    timeout=timeout_seconds,
                    check=False,
                )
                if res.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
                    return out_path.read_bytes()
            except Exception:
                logger.warning("On-demand ffmpeg poster capture failed for %s", clean_url[:80])
                continue
    return None


def ensure_clip_poster_url(clip) -> str:
    """
    Ensures an approved Clip has a persistent JPEG `poster_url` (and 480px WebP `thumbnail_url`)
    stored in default_storage/S3 so social previews and grid cards never fall back to blanks.
    Runs lazily on first preview request for older clips that predate automatic poster capture.
    """
    from django.core.files.base import ContentFile
    from apps.common.cdn import resolve_cdn_poster_url, resolve_cdn_video_url
    from apps.content.models import Clip

    existing = resolve_cdn_poster_url(clip.resolved_poster_url)
    if existing and not existing.lower().split("?")[0].endswith(".webp"):
        return existing

    raw_video = (clip.resolved_video_url or "").strip()
    if not raw_video:
        return existing

    resolved_src = resolve_cdn_video_url(raw_video)
    if not resolved_src:
        return existing

    is_image_post = clip.format == Clip.FormatChoices.POST or any(
        resolved_src.lower().split("?")[0].endswith(ext)
        for ext in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif")
    )

    jpeg_bytes: bytes | None = None
    if is_image_post:
        if any(
            resolved_src.lower().split("?")[0].endswith(ext)
            for ext in (".jpg", ".jpeg", ".png")
        ):
            return resolved_src
        # Convert WebP/AVIF image post once to JPEG for Open Graph compatibility
        try:
            import urllib.request

            req = urllib.request.Request(
                resolved_src, headers={"User-Agent": "BarakahPreviewBot/1.0"}
            )
            with urllib.request.urlopen(req, timeout=6) as resp:
                jpeg_bytes = convert_image_bytes_to_jpeg(resp.read())
        except Exception:
            return existing or resolved_src
    else:
        jpeg_bytes = extract_video_poster_from_url(
            resolved_src,
            duration_seconds=int(clip.duration_seconds or 10),
        )

    if not jpeg_bytes:
        return existing

    try:
        poster_key = f"posters/auto/{clip.id}.jpg"
        if default_storage.exists(poster_key):
            default_storage.delete(poster_key)
        saved_poster = default_storage.save(poster_key, ContentFile(jpeg_bytes))
        poster_url = resolve_cdn_poster_url(default_storage.url(saved_poster))

        update_kwargs: dict[str, str] = {"poster_url": poster_url}
        if not (clip.thumbnail_url or "").strip():
            webp_bytes = make_webp_thumbnail_bytes(jpeg_bytes)
            if webp_bytes:
                thumb_key = f"thumbs/auto/{clip.id}.webp"
                if default_storage.exists(thumb_key):
                    default_storage.delete(thumb_key)
                saved_thumb = default_storage.save(thumb_key, ContentFile(webp_bytes))
                update_kwargs["thumbnail_url"] = resolve_cdn_poster_url(
                    default_storage.url(saved_thumb)
                )

        Clip.all_objects.filter(id=clip.id).update(**update_kwargs)
        clip.poster_url = poster_url
        if "thumbnail_url" in update_kwargs:
            clip.thumbnail_url = update_kwargs["thumbnail_url"]
        return poster_url
    except Exception:
        logger.warning("Failed to persist on-demand poster for clip %s", clip.id, exc_info=True)
        return existing


def _build_hls_ladder(width: int, height: int) -> list[dict]:
    """
    Builds an adaptive multi-bitrate HLS ladder tailored to the source orientation & resolution
    without ever upscaling. Tier 0 (480p) is ALWAYS listed first in `master.m3u8` so mobile
    players start on a tiny ~200 KB first chunk in < 200ms before stepping up to 720p/1080p.
    """
    is_landscape = width >= height
    short_side = min(width, height) if (width > 0 and height > 0) else 720

    tiers: list[dict] = [
        {
            "name": "v0",
            "short_side": 480,
            "v_bitrate": "900k",
            "maxrate": "1100k",
            "bufsize": "1800k",
            "a_bitrate": "96k",
            "bandwidth": 1150000,
        }
    ]
    if short_side >= 680:
        tiers.append(
            {
                "name": "v1",
                "short_side": 720,
                "v_bitrate": "2200k",
                "maxrate": "2600k",
                "bufsize": "4400k",
                "a_bitrate": "128k",
                "bandwidth": 2600000,
            }
        )
    if short_side >= 1000:
        tiers.append(
            {
                "name": "v2",
                "short_side": 1080,
                "v_bitrate": "4200k",
                "maxrate": "4800k",
                "bufsize": "8400k",
                "a_bitrate": "128k",
                "bandwidth": 4800000,
            }
        )

    for tier in tiers:
        target_short = min(tier["short_side"], short_side) if short_side > 0 else tier["short_side"]
        if is_landscape:
            out_h = max(2, (target_short // 2) * 2)
            out_w = max(2, (int(round(out_h * (width / max(1, height)))) // 2) * 2) if width > 0 else 854
            scale_expr = (
                f"scale=-2:'min({target_short},ih)':force_original_aspect_ratio=decrease,"
                "scale=trunc(iw/2)*2:trunc(ih/2)*2"
            )
        else:
            out_w = max(2, (target_short // 2) * 2)
            out_h = max(2, (int(round(out_w * (height / max(1, width)))) // 2) * 2) if height > 0 else 854
            scale_expr = (
                f"scale='min({target_short},iw)':-2:force_original_aspect_ratio=decrease,"
                "scale=trunc(iw/2)*2:trunc(ih/2)*2"
            )
        tier["resolution"] = f"{out_w}x{out_h}"
        tier["scale_expr"] = scale_expr

    return tiers


def package_hls_to_storage(
    video_bytes: bytes,
    *,
    clip_id: str,
    suffix: str = ".mp4",
) -> str:
    """
    Encodes a video into a multi-bitrate HLS VOD package (480p + 720p + 1080p, 2-second TS segments),
    uploads all segments & playlists under `hls/<clip_id>/` in `default_storage` (S3/CloudFront or local),
    and returns the public URL to `master.m3u8`. Returns `""` safely if ffmpeg is unavailable or fails.
    """
    if not getattr(settings, "BARAKAH_HLS_ENABLED", True):
        return ""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin or not video_bytes:
        return ""

    max_seconds = int(getattr(settings, "BARAKAH_MAX_CLIP_DURATION_SECONDS", 180))
    hls_prefix = f"hls/{clip_id}"

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        src_path = tmp / f"src{suffix or '.mp4'}"
        src_path.write_bytes(video_bytes)

        width, height, has_audio = 720, 1280, True
        if shutil.which("ffprobe"):
            probe = _run_ffprobe(str(src_path))
            if probe and probe.get("streams"):
                vstreams = [s for s in probe["streams"] if s.get("codec_type") == "video"]
                astreams = [s for s in probe["streams"] if s.get("codec_type") == "audio"]
                if vstreams:
                    width = int(vstreams[0].get("width") or 720)
                    height = int(vstreams[0].get("height") or 1280)
                has_audio = bool(astreams)

        ladder = _build_hls_ladder(width, height)
        master_lines = ["#EXTM3U", "#EXT-X-VERSION:3"]
        succeeded_tiers: list[dict] = []

        for tier in ladder:
            tier_dir = tmp / tier["name"]
            tier_dir.mkdir(parents=True, exist_ok=True)
            playlist_path = tier_dir / "prog.m3u8"
            seg_pattern = str(tier_dir / "seg_%03d.ts")

            cmd = [
                ffmpeg_bin,
                "-y",
                "-i",
                str(src_path),
                "-t",
                str(max_seconds),
                "-map",
                "0:v:0",
                "-vf",
                tier["scale_expr"],
                "-c:v",
                "libx264",
                "-profile:v",
                "main" if tier["short_side"] <= 480 else "high",
                "-level",
                "4.0" if tier["short_side"] <= 720 else "4.1",
                "-pix_fmt",
                "yuv420p",
                "-b:v",
                tier["v_bitrate"],
                "-maxrate",
                tier["maxrate"],
                "-bufsize",
                tier["bufsize"],
                "-preset",
                "veryfast",
                "-g",
                "48",
                "-keyint_min",
                "48",
                "-sc_threshold",
                "0",
            ]
            if has_audio:
                cmd.extend(
                    [
                        "-map",
                        "0:a:0?",
                        "-c:a",
                        "aac",
                        "-b:a",
                        tier["a_bitrate"],
                        "-ar",
                        "48000",
                    ]
                )
            else:
                cmd.append("-an")

            cmd.extend(
                [
                    "-f",
                    "hls",
                    "-hls_time",
                    str(HLS_SEGMENT_SECONDS),
                    "-hls_playlist_type",
                    "vod",
                    "-hls_flags",
                    "independent_segments",
                    "-hls_segment_filename",
                    seg_pattern,
                    str(playlist_path),
                ]
            )
            res = subprocess.run(cmd, capture_output=True, timeout=240, check=False)
            if res.returncode == 0 and playlist_path.is_file() and playlist_path.stat().st_size > 0:
                succeeded_tiers.append(tier)
                master_lines.append(
                    f'#EXT-X-STREAM-INF:BANDWIDTH={tier["bandwidth"]},RESOLUTION={tier["resolution"]}'
                )
                master_lines.append(f'{tier["name"]}/prog.m3u8')

        if not succeeded_tiers:
            return ""

        for tier in succeeded_tiers:
            tier_dir = tmp / tier["name"]
            for file_path in sorted(tier_dir.iterdir()):
                if not file_path.is_file():
                    continue
                storage_key = f"{hls_prefix}/{tier['name']}/{file_path.name}"
                if default_storage.exists(storage_key):
                    default_storage.delete(storage_key)
                default_storage.save(storage_key, ContentFile(file_path.read_bytes()))

        master_content = ("\n".join(master_lines) + "\n").encode("utf-8")
        master_key = f"{hls_prefix}/master.m3u8"
        if default_storage.exists(master_key):
            default_storage.delete(master_key)
        saved_master_key = default_storage.save(master_key, ContentFile(master_content))
        return default_storage.url(saved_master_key)


def _package_hls_for_clip(clip_id: str) -> None:
    from apps.content.media_cleanup import delete_hls_package
    from apps.content.models import Clip

    live = Clip.objects.filter(id=clip_id, verification_status=Clip.VerificationStatus.APPROVED)
    clip = live.first()
    if not clip or not clip.video_file:
        return
    try:
        with clip.video_file.open("rb") as source:
            video_bytes = source.read()
        manifest_url = package_hls_to_storage(video_bytes, clip_id=clip_id, suffix=".mp4")
        if not manifest_url:
            return
        # The clip may have been taken down while ffmpeg was running
        if live.update(hls_manifest_url=manifest_url):
            logger.info("HLS adaptive manifest packaged for clip %s", clip_id)
        else:
            delete_hls_package(clip_id)
    except Exception:
        logger.warning(
            "Background HLS packaging failed for clip %s; MP4 fallback remains active",
            clip_id,
            exc_info=True,
        )


def enqueue_hls_packaging(clip_id: str) -> None:
    """
    Queues multi-bitrate HLS packaging after publish commits so publishing stays
    instant while the clip upgrades from MP4 to adaptive HLS. Only the id is
    queued, so waiting jobs hold no video in memory.
    Skipped during synchronous test runs (`MODERATION_SYNC_MODE=True`).
    """
    if not getattr(settings, "BARAKAH_HLS_ENABLED", True):
        return
    if getattr(settings, "MODERATION_SYNC_MODE", False):
        return
    if not shutil.which("ffmpeg"):
        return
    background.submit("media", _package_hls_for_clip, str(clip_id))


def _normalize_video_with_ffmpeg(
    ffmpeg_bin: str,
    src_path: Path,
    out_path: Path,
    *,
    max_seconds: int,
    has_audio: bool,
) -> bool:
    """
    Normalizes an uploaded video into a universally playable, crisp, fast-starting MP4:
    - H.264 High Profile (yuv420p 8-bit SDR — fixes iPhone HEVC/10-bit HDR color & compatibility)
    - Capped at 1080p (1080x1920 portrait / 1920x1080 landscape, never upscaling lower-res sources)
    - CRF 22 (`-preset veryfast`) for Instagram-grade sharpness at efficient streaming bitrates
    - `-movflags +faststart` so playback begins in < 300ms over CloudFront
    - AAC 128 kbps stereo with EBU R128 loudness normalization (`loudnorm`) when audio is present
    - Automatically enforces the strict 180s (`max_seconds`) clip cap
    """
    scale_filter = (
        "scale='if(gt(iw,ih),min(1920,iw),min(1080,iw))':"
        "'if(gt(iw,ih),min(1080,ih),min(1920,ih))':"
        "force_original_aspect_ratio=decrease,"
        "scale=trunc(iw/2)*2:trunc(ih/2)*2"
    )
    base_cmd = [
        ffmpeg_bin,
        "-y",
        "-i",
        str(src_path),
        "-t",
        str(max_seconds),
        "-map",
        "0:v:0",
        "-vf",
        scale_filter,
        "-c:v",
        "libx264",
        "-profile:v",
        "high",
        "-level",
        "4.1",
        "-pix_fmt",
        "yuv420p",
        "-crf",
        str(VIDEO_NORMALIZE_CRF),
        "-preset",
        VIDEO_NORMALIZE_PRESET,
        "-movflags",
        "+faststart",
    ]
    if has_audio:
        cmd_with_loudnorm = [
            *base_cmd,
            "-map",
            "0:a:0?",
            "-af",
            "loudnorm=I=-16:TP=-1.5:LRA=11",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-ar",
            "48000",
            str(out_path),
        ]
        res = subprocess.run(cmd_with_loudnorm, capture_output=True, timeout=240, check=False)
        if res.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
            return True
        cmd_plain_audio = [
            *base_cmd,
            "-map",
            "0:a:0?",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-ar",
            "48000",
            str(out_path),
        ]
        res2 = subprocess.run(cmd_plain_audio, capture_output=True, timeout=240, check=False)
        return res2.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0

    cmd_video_only = [*base_cmd, "-an", str(out_path)]
    res = subprocess.run(cmd_video_only, capture_output=True, timeout=240, check=False)
    return res.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0


def probe_and_normalize(upload: UploadedMedia) -> ProbeResult:
    """
    S1 File check & Tier-1 Media Quality Normalization:
    - Images: EXIF-transposes & strips GPS/camera EXIF, caps resolution at <= 1920px,
      saves crisp progressive JPEG / WebP (`quality=88`), computes SHA-256.
    - Videos: probes duration/dimensions via ffprobe, normalizes via ffmpeg into universal
      1080p-capped H.264 High (`yuv420p`, CRF 22, `+faststart`, `loudnorm` AAC 128k, <= 180s),
      and updates final normalized bytes, dimensions, duration, and SHA-256.
    """
    q_storage = get_quarantine_storage()
    try:
        raw_bytes = read_quarantine_bytes(upload.storage_key)
    except Exception as exc:
        return ProbeResult(ok=False, error=f"Could not read uploaded file: {exc}")

    if not raw_bytes:
        return ProbeResult(ok=False, error="Uploaded file is empty.")

    if upload.media_type == UploadedMedia.MediaType.IMAGE:
        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                img = ImageOps.exif_transpose(img)
                fmt = (img.format or "JPEG").upper()
                if img.width > MAX_IMAGE_SIDE_PX or img.height > MAX_IMAGE_SIDE_PX:
                    img.thumbnail((MAX_IMAGE_SIDE_PX, MAX_IMAGE_SIDE_PX), Image.Resampling.LANCZOS)
                out_buf = io.BytesIO()
                save_fmt = "PNG" if fmt == "PNG" else ("WEBP" if fmt == "WEBP" else "JPEG")
                if save_fmt == "JPEG":
                    if img.mode not in ("RGB", "L"):
                        img = img.convert("RGB")
                    # Saving without `exif=` strips GPS and camera metadata (§6.1)
                    img.save(
                        out_buf,
                        format="JPEG",
                        quality=IMAGE_JPEG_QUALITY,
                        optimize=True,
                        progressive=True,
                    )
                elif save_fmt == "WEBP":
                    img.save(out_buf, format="WEBP", quality=IMAGE_JPEG_QUALITY, method=4)
                else:
                    img.save(out_buf, format="PNG", optimize=True)
                cleaned = out_buf.getvalue()
                width, height = img.size
        except Exception as exc:
            return ProbeResult(ok=False, error=f"Corrupted or unsupported image: {exc}")

        sha = compute_sha256(cleaned)
        if cleaned != raw_bytes:
            try:
                q_storage.delete(upload.storage_key)
                q_storage.save(upload.storage_key, ContentFile(cleaned))
            except Exception:
                logger.warning("Could not overwrite stripped image in quarantine %s", upload.storage_key)
                sha = compute_sha256(raw_bytes)
                cleaned = raw_bytes

        UploadedMedia.objects.filter(id=upload.id).update(
            sha256=sha,
            size_bytes=len(cleaned),
            width=width,
            height=height,
        )
        upload.sha256 = sha
        upload.size_bytes = len(cleaned)
        upload.width = width
        upload.height = height
        return ProbeResult(ok=True, sha256=sha, width=width, height=height)

    # Video probing, 1080p H.264/faststart/loudnorm normalization, and <= 180s auto-trim
    max_seconds = int(getattr(settings, "BARAKAH_MAX_CLIP_DURATION_SECONDS", 180))
    duration_ms: int | None = None
    width: int | None = None
    height: int | None = None
    final_bytes = raw_bytes

    suffix = Path(upload.storage_key).suffix or ".mp4"
    ffmpeg_bin = shutil.which("ffmpeg")
    if shutil.which("ffprobe"):
        with tempfile.TemporaryDirectory() as tmpdir:
            src_path = Path(tmpdir) / f"in{suffix}"
            src_path.write_bytes(raw_bytes)
            probe = _run_ffprobe(str(src_path))
            if not probe or not probe.get("streams"):
                return ProbeResult(ok=False, error="Unreadable or invalid video stream.")

            video_streams = [
                s for s in probe.get("streams", []) if s.get("codec_type") == "video"
            ]
            if not video_streams:
                return ProbeResult(ok=False, error="Uploaded video file contains no video track.")

            audio_streams = [
                s for s in probe.get("streams", []) if s.get("codec_type") == "audio"
            ]
            vstream = video_streams[0]
            width = int(vstream.get("width") or 0) or None
            height = int(vstream.get("height") or 0) or None
            raw_dur = probe.get("format", {}).get("duration") or vstream.get("duration")
            if raw_dur:
                try:
                    duration_secs = float(raw_dur)
                    duration_ms = int(duration_secs * 1000)
                except (TypeError, ValueError):
                    duration_ms = None

            if ffmpeg_bin:
                normalized_path = Path(tmpdir) / "normalized.mp4"
                try:
                    normalized_ok = _normalize_video_with_ffmpeg(
                        ffmpeg_bin,
                        src_path,
                        normalized_path,
                        max_seconds=max_seconds,
                        has_audio=bool(audio_streams),
                    )
                except Exception:
                    logger.warning(
                        "ffmpeg normalization failed for %s; falling back to trim/raw",
                        upload.storage_key,
                        exc_info=True,
                    )
                    normalized_ok = False

                if normalized_ok:
                    final_bytes = normalized_path.read_bytes()
                    norm_probe = _run_ffprobe(str(normalized_path))
                    if norm_probe and norm_probe.get("streams"):
                        norm_vs = [
                            s for s in norm_probe["streams"] if s.get("codec_type") == "video"
                        ]
                        if norm_vs:
                            width = int(norm_vs[0].get("width") or width or 0) or width
                            height = int(norm_vs[0].get("height") or height or 0) or height
                        norm_dur = norm_probe.get("format", {}).get("duration")
                        if norm_dur:
                            try:
                                duration_ms = min(
                                    int(float(norm_dur) * 1000), max_seconds * 1000
                                )
                            except (TypeError, ValueError):
                                pass
                    try:
                        q_storage.delete(upload.storage_key)
                        q_storage.save(upload.storage_key, ContentFile(final_bytes))
                    except Exception:
                        logger.warning(
                            "Could not save normalized video back to quarantine %s",
                            upload.storage_key,
                        )
                elif duration_ms and duration_ms > max_seconds * 1000:
                    trimmed_path = Path(tmpdir) / f"trimmed{suffix}"
                    res = subprocess.run(
                        [
                            ffmpeg_bin,
                            "-y",
                            "-i",
                            str(src_path),
                            "-t",
                            str(max_seconds),
                            "-c",
                            "copy",
                            str(trimmed_path),
                        ],
                        capture_output=True,
                        timeout=90,
                        check=False,
                    )
                    if res.returncode == 0 and trimmed_path.is_file() and trimmed_path.stat().st_size > 0:
                        final_bytes = trimmed_path.read_bytes()
                        duration_ms = max_seconds * 1000
                        try:
                            q_storage.delete(upload.storage_key)
                            q_storage.save(upload.storage_key, ContentFile(final_bytes))
                        except Exception:
                            logger.warning(
                                "Could not save trimmed video back to quarantine %s",
                                upload.storage_key,
                            )

    sha = compute_sha256(final_bytes)
    UploadedMedia.objects.filter(id=upload.id).update(
        sha256=sha,
        size_bytes=len(final_bytes),
        duration_ms=duration_ms,
        width=width,
        height=height,
    )
    upload.sha256 = sha
    upload.size_bytes = len(final_bytes)
    upload.duration_ms = duration_ms
    upload.width = width
    upload.height = height
    return ProbeResult(
        ok=True,
        sha256=sha,
        duration_ms=duration_ms,
        width=width,
        height=height,
    )


def prepare_for_ai(uploads: list[UploadedMedia]) -> PreparedMedia:
    """
    S5 Media preparation for Gemini (§7.3, §8):
    - Image posts: resizes each image to ~512 px JPEG and computes its 64-bit dHash.
    - Videos: when `ffmpeg` is available, samples randomized frames (>= 1 per 10s, max 30),
      deduplicates consecutive near-identical frames (dHash <= 6 bits), and extracts mono
      silence-trimmed audio; otherwise attaches the video inline (<= 18 MB).
    """
    if not uploads:
        return PreparedMedia(kind="image", sha256="")

    first = uploads[0]
    if first.media_type == UploadedMedia.MediaType.IMAGE:
        frames: list[bytes] = []
        phashes: list[int] = []
        for up in uploads:
            raw = read_quarantine_bytes(up.storage_key)
            with Image.open(io.BytesIO(raw)) as img:
                frames.append(_resize_to_jpeg(img, max_side=AI_FRAME_MAX_SIDE_PX))
                phashes.append(compute_dhash_64(img))
        return PreparedMedia(
            kind="images" if len(uploads) > 1 else "image",
            sha256=first.sha256,
            frames=frames,
            frame_phashes=phashes,
        )

    # Video upload
    raw_video = read_quarantine_bytes(first.storage_key)
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return PreparedMedia(
            kind="video",
            sha256=first.sha256,
            duration_ms=first.duration_ms,
            fallback_video_bytes=(
                raw_video if len(raw_video) <= MAX_INLINE_VIDEO_FALLBACK_BYTES else None
            ),
            fallback_video_mime=first.mime or "video/mp4",
        )

    duration_secs = max(1.0, (first.duration_ms or 30_000) / 1000.0)
    num_buckets = max(4, min(MAX_AI_FRAMES, int(duration_secs // 10) + 2))
    bucket_len = duration_secs / num_buckets
    # Randomized offset inside each bucket so violations can't hide at fixed timestamps (§8 #2)
    sample_times = [
        round(min(duration_secs - 0.1, (i + random.uniform(0.15, 0.85)) * bucket_len), 2)
        for i in range(num_buckets)
    ]

    frames: list[bytes] = []
    timestamps_ms: list[int] = []
    phashes: list[int] = []
    audio_bytes: bytes | None = None

    suffix = Path(first.storage_key).suffix or ".mp4"
    with tempfile.TemporaryDirectory() as tmpdir:
        src_path = Path(tmpdir) / f"src{suffix}"
        src_path.write_bytes(raw_video)

        for idx, ts in enumerate(sample_times):
            out_jpg = Path(tmpdir) / f"f_{idx:02d}.jpg"
            proc = subprocess.run(
                [
                    ffmpeg_bin,
                    "-y",
                    "-ss",
                    str(ts),
                    "-i",
                    str(src_path),
                    "-frames:v",
                    "1",
                    "-vf",
                    f"scale='min({AI_FRAME_MAX_SIDE_PX},iw)':-2",
                    "-q:v",
                    "5",
                    str(out_jpg),
                ],
                capture_output=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0 and out_jpg.is_file():
                jpg_bytes = out_jpg.read_bytes()
                with Image.open(io.BytesIO(jpg_bytes)) as img:
                    h = compute_dhash_64(img)
                if phashes and hamming_distance(phashes[-1], h) <= PHASH_DEDUP_BITS:
                    continue
                frames.append(jpg_bytes)
                timestamps_ms.append(int(ts * 1000))
                phashes.append(h)

        # Extract mono silence-trimmed audio (MP3, 16 kHz)
        out_audio = Path(tmpdir) / "audio.mp3"
        a_proc = subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-i",
                str(src_path),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-b:a",
                "32k",
                "-af",
                "silenceremove=stop_periods=-1:stop_duration=0.6:stop_threshold=-40dB",
                str(out_audio),
            ],
            capture_output=True,
            timeout=45,
            check=False,
        )
        if a_proc.returncode == 0 and out_audio.is_file() and out_audio.stat().st_size > 256:
            audio_bytes = out_audio.read_bytes()
        audio_missing = False
        if a_proc.returncode != 0:
            probe = _run_ffprobe(str(src_path))
            audio_missing = probe is None or any(
                s.get("codec_type") == "audio" for s in probe.get("streams", [])
            )

    return PreparedMedia(
        kind="video",
        sha256=first.sha256,
        duration_ms=first.duration_ms,
        frames=frames,
        frame_timestamps_ms=timestamps_ms,
        frame_phashes=phashes,
        audio=audio_bytes,
        audio_missing=audio_missing,
    )
