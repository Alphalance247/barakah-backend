"""
Management command to backfill crisp HD JPEG poster thumbnails for existing
approved video clips that do not yet have a `poster_url` / `poster_image`.

Usage:
    python manage.py generate_clip_posters
    python manage.py generate_clip_posters --limit 25
    python manage.py generate_clip_posters --dry-run
"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import urllib.request
import uuid

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from apps.common.cdn import resolve_cdn_poster_url, resolve_cdn_video_url
from apps.content.models import Clip
from apps.moderation.media import (
    VIDEO_POSTER_MAX_SIDE_PX,
    make_webp_thumbnail_bytes,
    package_hls_to_storage,
)


def _extract_poster_from_url(ffmpeg_bin: str, video_url: str, duration_seconds: int) -> bytes | None:
    """
    Uses ffmpeg directly against the HTTP/CloudFront URL (with byte-range seeking) so
    only a tiny fraction of the video needs to be fetched to capture a crisp HD JPEG frame.
    """
    seek_sec = min(3.0, max(0.3, (duration_seconds or 10) * 0.15))
    if duration_seconds and duration_seconds < 2:
        seek_sec = 0.0

    with tempfile.TemporaryDirectory() as tmpdir:
        out_path = Path(tmpdir) / "poster.jpg"
        for try_seek in (seek_sec, 0.0):
            cmd = [
                ffmpeg_bin,
                "-y",
                "-ss",
                f"{try_seek:.2f}",
                "-i",
                video_url,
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
            res = subprocess.run(cmd, capture_output=True, timeout=45, check=False)
            if res.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
                return out_path.read_bytes()

        # Fallback: download video bytes if ffmpeg direct HTTP seek wasn't supported
        try:
            req = urllib.request.Request(video_url, headers={"User-Agent": "BarakahPosterBot/1.0"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
            if raw:
                src_path = Path(tmpdir) / "clip.mp4"
                src_path.write_bytes(raw)
                res = subprocess.run(
                    [
                        ffmpeg_bin,
                        "-y",
                        "-ss",
                        f"{seek_sec:.2f}",
                        "-i",
                        str(src_path),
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
                    ],
                    capture_output=True,
                    timeout=45,
                    check=False,
                )
                if res.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
                    return out_path.read_bytes()
        except Exception:
            return None
    return None


class Command(BaseCommand):
    help = (
        "Generate HD JPEG posters, lightweight 480px WebP grid thumbnails, and (with --hls) "
        "multi-bitrate HLS streams for existing approved clips."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--limit",
            type=int,
            default=0,
            help="Maximum number of clips to process (0 = all missing assets).",
        )
        parser.add_argument(
            "--hls",
            action="store_true",
            help="Also generate multi-bitrate HLS (480p/720p/1080p) playlists for clips missing hls_manifest_url.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview which clips would be processed without writing to S3 or the DB.",
        )

    def handle(self, *args, **options):
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            raise CommandError(
                "ffmpeg is required on PATH to generate posters, thumbnails, and HLS streams. "
                "Install ffmpeg locally or run this inside the Railway container."
            )

        limit = int(options.get("limit") or 0)
        include_hls = bool(options.get("hls"))
        dry_run = bool(options.get("dry_run"))

        missing_filter = (
            Q(poster_url="")
            | Q(poster_url__isnull=True)
            | Q(thumbnail_url="")
            | Q(thumbnail_url__isnull=True)
        )
        if include_hls:
            missing_filter |= Q(hls_manifest_url="") | Q(hls_manifest_url__isnull=True)

        qs = (
            Clip.objects.filter(verification_status=Clip.VerificationStatus.APPROVED)
            .exclude(Q(video_url="") & Q(video_file=""))
            .filter(missing_filter)
            .order_by("-created_at")
        )
        if limit > 0:
            qs = qs[:limit]

        clips = list(qs)
        total = len(clips)
        self.stdout.write(
            f"Found {total} approved video clip(s) needing poster/WebP{'/HLS' if include_hls else ''} optimization."
        )
        if total == 0:
            return

        now = timezone.now()
        succeeded = 0
        failed = 0

        for idx, clip in enumerate(clips, start=1):
            video_url = resolve_cdn_video_url(clip.resolved_video_url)
            if not video_url:
                failed += 1
                continue

            needs_poster = not (clip.poster_url or "").strip()
            needs_thumb = not (clip.thumbnail_url or "").strip()
            needs_hls = include_hls and not (clip.hls_manifest_url or "").strip()

            if dry_run:
                tasks = [t for t, flag in (("poster", needs_poster), ("webp-thumb", needs_thumb), ("hls", needs_hls)) if flag]
                self.stdout.write(
                    f"[{idx}/{total}] DRY-RUN {clip.id} ({clip.title[:35]}) -> {', '.join(tasks)}"
                )
                succeeded += 1
                continue

            update_kwargs: dict = {}
            poster_bytes: bytes | None = None

            if needs_poster:
                poster_bytes = _extract_poster_from_url(
                    ffmpeg_bin, video_url, int(clip.duration_seconds or 15)
                )
                if poster_bytes:
                    target_key = f"posters/{now.year}/{now.month:02d}/{uuid.uuid4().hex}.jpg"
                    saved_key = default_storage.save(target_key, ContentFile(poster_bytes))
                    update_kwargs["poster_image"] = saved_key
                    update_kwargs["poster_url"] = default_storage.url(saved_key)

            if needs_thumb:
                source_img_bytes = poster_bytes
                if not source_img_bytes and clip.resolved_poster_url:
                    try:
                        p_url = resolve_cdn_poster_url(clip.resolved_poster_url)
                        req = urllib.request.Request(p_url, headers={"User-Agent": "BarakahPosterBot/1.0"})
                        with urllib.request.urlopen(req, timeout=20) as resp:
                            source_img_bytes = resp.read()
                    except Exception:
                        source_img_bytes = None
                if not source_img_bytes:
                    source_img_bytes = _extract_poster_from_url(
                        ffmpeg_bin, video_url, int(clip.duration_seconds or 15)
                    )
                if source_img_bytes:
                    webp_bytes = make_webp_thumbnail_bytes(source_img_bytes)
                    if webp_bytes:
                        thumb_key = f"thumbs/{now.year}/{now.month:02d}/{uuid.uuid4().hex}.webp"
                        saved_thumb = default_storage.save(thumb_key, ContentFile(webp_bytes))
                        update_kwargs["thumbnail_url"] = default_storage.url(saved_thumb)

            if needs_hls:
                try:
                    req = urllib.request.Request(video_url, headers={"User-Agent": "BarakahHlsBot/1.0"})
                    with urllib.request.urlopen(req, timeout=60) as resp:
                        raw_video = resp.read()
                    manifest_url = package_hls_to_storage(raw_video, clip_id=str(clip.id))
                    if manifest_url:
                        update_kwargs["hls_manifest_url"] = manifest_url
                except Exception as exc:
                    self.stderr.write(f"[{idx}/{total}] HLS FAILED for {clip.id}: {exc}")

            if update_kwargs:
                Clip.objects.filter(id=clip.id).update(**update_kwargs)
                succeeded += 1
                self.stdout.write(
                    f"[{idx}/{total}] OK {clip.id} updated: {', '.join(update_kwargs.keys())}"
                )
            else:
                failed += 1
                self.stderr.write(f"[{idx}/{total}] FAILED {clip.id}")

        self.stdout.write(
            self.style.SUCCESS(
                f"Done: {succeeded} clip(s) optimized, {failed} failed."
            )
        )
