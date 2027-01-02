"""
Idempotent management command to import curated clip metadata (with already-live
S3/CloudFront URLs) into the configured database (e.g. Neon PostgreSQL on Railway).

Usage:
    python manage.py import_curated_clips
    python manage.py import_curated_clips --file apps/content/fixtures/curated_clips_batch1.json --creator-email al.moshood017@gmail.com
"""
import json
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.accounts.models import User
from apps.content.models import Clip


DEFAULT_FIXTURE = "apps/content/fixtures/curated_clips_batch1.json"


class Command(BaseCommand):
    help = "Import curated clip metadata (CloudFront URLs) idempotently into the active database."

    def add_arguments(self, parser):
        parser.add_argument(
            "--file",
            type=str,
            default=DEFAULT_FIXTURE,
            help=f"Path to JSON export file (default: {DEFAULT_FIXTURE}).",
        )
        parser.add_argument(
            "--creator-email",
            type=str,
            default="al.moshood017@gmail.com",
            help="Email of the admin/creator account that should own imported clips.",
        )

    def handle(self, *args, **options):
        fixture_path = Path(options["file"])
        if not fixture_path.is_absolute():
            fixture_path = Path(settings.BASE_DIR) / fixture_path
        if not fixture_path.is_file():
            raise CommandError(f"Fixture file not found: {fixture_path}")

        creator_email = str(options["creator_email"]).strip()
        creator = User.objects.filter(email__iexact=creator_email).first()
        if creator is None:
            raise CommandError(
                f"Creator with email '{creator_email}' was not found in this database."
            )

        items = json.loads(fixture_path.read_text(encoding="utf-8"))
        created_count = 0
        skipped_count = 0
        now = timezone.now()

        for item in items:
            video_url = (item.get("video_url") or "").strip()
            if not video_url:
                continue
            if Clip.all_objects.filter(video_url=video_url).exists():
                skipped_count += 1
                continue

            Clip.objects.create(
                creator=creator,
                format=item.get("format") or Clip.FormatChoices.REEL,
                aspect_ratio=item.get("aspect_ratio") or "16:9",
                title=(item.get("title") or "Islamic Reflection")[:75],
                caption=item.get("caption") or "",
                duration_seconds=int(item.get("duration_seconds") or 60),
                filter_key=item.get("filter_key") or "quran",
                category_label=item.get("category_label") or "Quran & Tafsir",
                topic_tags=item.get("topic_tags") or [item.get("category_label") or "Quran & Tafsir"],
                scholar_name=(item.get("scholar_name") or "")[:100],
                video_url=video_url,
                poster_url=(item.get("poster_url") or "").strip(),
                thumbnail_url=(item.get("thumbnail_url") or "").strip(),
                verification_status=Clip.VerificationStatus.APPROVED,
                published_at=now,
            )
            created_count += 1

        approved_total = Clip.objects.filter(
            creator=creator, verification_status=Clip.VerificationStatus.APPROVED
        ).count()
        all_total = Clip.objects.filter(creator=creator).count()
        User.objects.filter(pk=creator.pk).update(
            approved_uploads=approved_total,
            uploads_count=all_total,
        )

        self.stdout.write(
            self.style.SUCCESS(
                f"Import complete for {creator.username} ({creator.email}): "
                f"{created_count} created, {skipped_count} already existed."
            )
        )
