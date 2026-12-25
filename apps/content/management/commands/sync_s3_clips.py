"""
Management command to import media files already uploaded directly to S3 (`media/videos/` and `media/posters/`)
into Django's `Clip` catalog as APPROVED clips, skipping already-linked files and identical binary duplicates (ETag).

Usage:
  python manage.py sync_s3_clips --dry-run
  python manage.py sync_s3_clips --creator smartsoul
"""
import os
import re
from pathlib import Path

import boto3
from django.conf import settings
from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.accounts.models import User
from apps.content.models import Clip

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
HEX_NAME_RE = re.compile(r"^[0-9a-f]{16,}$", re.IGNORECASE)


def _friendly_title(filename: str, is_image: bool) -> str:
    stem = Path(filename).stem.strip()
    if not stem or HEX_NAME_RE.match(stem):
        return "Islamic Reflection" if is_image else "Beneficial Reminder"
    cleaned = re.sub(r"[_\-]+", " ", stem).strip()
    return cleaned[:120] if cleaned else ("Islamic Reflection" if is_image else "Beneficial Reminder")


class Command(BaseCommand):
    help = "Import direct S3 uploads under media/videos/ (and media/posters/) into Clip rows as APPROVED."

    def add_arguments(self, parser):
        parser.add_argument(
            "--creator",
            default="smartsoul",
            help="Username or email of the admin/creator who owns imported clips (default: smartsoul).",
        )
        parser.add_argument(
            "--prefixes",
            nargs="+",
            default=["media/videos/", "media/posters/"],
            help="S3 key prefixes to scan (default: media/videos/ media/posters/).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would be imported without writing to the database.",
        )

    def handle(self, *args, **options):
        bucket = getattr(settings, "AWS_STORAGE_BUCKET_NAME", "")
        if not bucket:
            raise CommandError("AWS_STORAGE_BUCKET_NAME is not configured.")

        creator_ident = options["creator"].strip()
        creator = (
            User.objects.filter(username__iexact=creator_ident).first()
            or User.objects.filter(email__iexact=creator_ident).first()
            or User.objects.filter(is_superuser=True).first()
        )
        if not creator:
            raise CommandError(f"Could not find creator user '{creator_ident}'.")

        s3 = boto3.client(
            "s3",
            region_name=settings.AWS_S3_REGION_NAME,
            aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
            aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
            endpoint_url=getattr(settings, "AWS_S3_ENDPOINT_URL", None),
        )

        # Collect existing storage keys already referenced in Clip table
        existing_keys: set[str] = set()
        for clip in Clip.objects.all().only("video_file", "video_url", "poster_image", "poster_url"):
            if clip.video_file and clip.video_file.name:
                existing_keys.add(clip.video_file.name.lstrip("/"))
            if clip.poster_image and clip.poster_image.name:
                existing_keys.add(clip.poster_image.name.lstrip("/"))
            for url in (clip.video_url or "", clip.poster_url or ""):
                if "/media/" in url:
                    existing_keys.add(url.split("/media/", 1)[1].split("?", 1)[0].lstrip("/"))

        # List all S3 objects across requested prefixes
        paginator = s3.get_paginator("list_objects_v2")
        all_objects: list[dict] = []
        for prefix in options["prefixes"]:
            for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
                for obj in page.get("Contents", []):
                    key = obj["Key"]
                    if key.endswith("/") or obj.get("Size", 0) == 0:
                        continue
                    all_objects.append(obj)

        # Build set of ETags already present among existing linked S3 keys so duplicate copies are skipped
        seen_etags: set[str] = set()
        for obj in all_objects:
            rel_key = obj["Key"][len("media/"):] if obj["Key"].startswith("media/") else obj["Key"]
            if rel_key in existing_keys:
                etag = (obj.get("ETag") or "").strip('"')
                if etag:
                    seen_etags.add(etag)

        # Sort oldest -> newest so created_at order reflects upload order
        all_objects.sort(key=lambda o: o["LastModified"])

        created_videos = 0
        created_images = 0
        skipped_existing = 0
        skipped_duplicate = 0
        skipped_unsupported = 0
        now = timezone.now()
        dry_run = options["dry_run"]

        for obj in all_objects:
            full_key = obj["Key"]
            rel_key = full_key[len("media/"):] if full_key.startswith("media/") else full_key
            ext = os.path.splitext(rel_key)[1].lower()

            if ext not in VIDEO_EXTS and ext not in IMAGE_EXTS:
                skipped_unsupported += 1
                continue

            if rel_key in existing_keys:
                skipped_existing += 1
                continue

            etag = (obj.get("ETag") or "").strip('"')
            if etag and etag in seen_etags:
                skipped_duplicate += 1
                continue
            if etag:
                seen_etags.add(etag)

            is_image = ext in IMAGE_EXTS
            title = _friendly_title(rel_key, is_image=is_image)
            try:
                public_url = default_storage.url(rel_key)
            except Exception:
                cdn = getattr(settings, "AWS_S3_CUSTOM_DOMAIN", "")
                public_url = f"https://{cdn}/media/{rel_key}" if cdn else ""

            if not dry_run:
                clip = Clip(
                    creator=creator,
                    title=title,
                    caption=title,
                    format=Clip.FormatChoices.POST if is_image else Clip.FormatChoices.REEL,
                    aspect_ratio="1:1" if is_image else "9:16",
                    duration_seconds=15 if is_image else 60,
                    filter_key="quran",
                    category_label="Islamic Reminder",
                    topic_tags=["Quran Tadabbur"],
                    scholar_name="",
                    verification_status=Clip.VerificationStatus.APPROVED,
                    verification_step="finalising",
                    verified_at=now,
                    published_at=now,
                    allow_tadabbur=True,
                    share_global_explore=True,
                )
                if is_image:
                    clip.poster_image.name = rel_key
                    clip.poster_url = public_url
                else:
                    clip.video_file.name = rel_key
                    clip.video_url = public_url
                clip.save()

            existing_keys.add(rel_key)
            if is_image:
                created_images += 1
            else:
                created_videos += 1

        if not dry_run and (created_videos or created_images):
            approved_total = Clip.objects.filter(
                creator=creator,
                verification_status=Clip.VerificationStatus.APPROVED,
            ).count()
            User.objects.filter(id=creator.id).update(uploads_count=approved_total)

        mode_label = "DRY RUN" if dry_run else "IMPORTED"
        self.stdout.write(
            self.style.SUCCESS(
                f"[{mode_label}] creator=@{creator.username} | "
                f"videos={created_videos}, images={created_images} | "
                f"skipped_existing={skipped_existing}, skipped_duplicates={skipped_duplicate}, "
                f"skipped_unsupported={skipped_unsupported}"
            )
        )
