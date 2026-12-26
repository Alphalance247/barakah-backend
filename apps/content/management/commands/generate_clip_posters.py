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

from apps.common.cdn import resolve_cdn_video_url
from apps.content.models import Clip
from apps.moderation.media import VIDEO_POSTER_MAX_SIDE_PX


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
    help = "Generate and upload crisp HD JPEG poster thumbnails for existing approved clips missing posters."

    def add_arguments(self, parser):
        parser.add_argument(
            "--limit",
            type=int,
            default=0,
            help="Maximum number of clips to process (0 = all missing posters).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview which clips would receive posters without writing to S3 or the DB.",
        )

    def handle(self, *args, **options):
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            raise CommandError(
                "ffmpeg is required on PATH to generate video posters. "
                "Install ffmpeg locally or run this inside the Railway container."
            )

        limit = int(options.get("limit") or 0)
        dry_run = bool(options.get("dry_run"))

        qs = (
            Clip.objects.filter(verification_status=Clip.VerificationStatus.APPROVED)
            .exclude(Q(video_url="") & Q(video_file=""))
            .filter(Q(poster_url="") | Q(poster_url__isnull=True))
            .order_by("-created_at")
        )
        if limit > 0:
            qs = qs[:limit]

        clips = list(qs)
        total = len(clips)
        self.stdout.write(f"Found {total} approved video clip(s) missing HD posters.")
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

            if dry_run:
                self.stdout.write(f"[{idx}/{total}] DRY-RUN would generate poster for {clip.id} ({clip.title[:40]})")
                succeeded += 1
                continue

            poster_bytes = _extract_poster_from_url(
                ffmpeg_bin, video_url, int(clip.duration_seconds or 15)
            )
            if not poster_bytes:
                self.stderr.write(f"[{idx}/{total}] FAILED extracting frame for {clip.id}")
                failed += 1
                continue

            target_key = f"posters/{now.year}/{now.month:02d}/{uuid.uuid4().hex}.jpg"
            saved_key = default_storage.save(target_key, ContentFile(poster_bytes))
            poster_url = default_storage.url(saved_key)
            Clip.objects.filter(id=clip.id).update(
                poster_image=saved_key,
                poster_url=poster_url,
            )
            succeeded += 1
            self.stdout.write(
                f"[{idx}/{total}] OK {clip.id} -> {saved_key} ({len(poster_bytes) // 1024} KB)"
            )

        self.stdout.write(
            self.style.SUCCESS(
                f"Done: {succeeded} poster(s) generated, {failed} failed."
            )
        )
