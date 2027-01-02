"""
Management command to ingest short (<= 3 min), watermark-free Islamic video clips
from Internet Archive (archive.org) through Barakah's standard AI moderation pipeline.

Usage:
    python manage.py ingest_archive_clips --limit 10 --dry-run
    python manage.py ingest_archive_clips --limit 10
"""
from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.core.management.base import BaseCommand
from django.test import override_settings

from apps.content.archive_ingestion import (
    get_or_create_curated_creator,
    ingest_single_candidate,
    search_archive_candidates,
)
from apps.content.models import Topic


class Command(BaseCommand):
    help = (
        "Ingest watermark-free short (<= 3 min) Islamic clips from Internet Archive "
        "through Barakah's standard Gemini moderation pipeline."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--limit",
            type=int,
            default=10,
            help="Target number of approved clips to publish (default: 10).",
        )
        parser.add_argument(
            "--max-candidates",
            type=int,
            default=40,
            help="Maximum archive.org candidates to inspect (default: 40).",
        )
        parser.add_argument(
            "--creator-email",
            type=str,
            default="al.moshood017@gmail.com",
            help="Email of an existing admin/creator account to own ingested clips (checked before --creator-username).",
        )
        parser.add_argument(
            "--creator-username",
            type=str,
            default="barakah_archive",
            help="Fallback username if --creator-email is not found.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="List matching Internet Archive candidates without downloading or publishing.",
        )
        parser.add_argument(
            "--keep-rejected",
            action="store_true",
            help="Keep clips that fail moderation in the review queue instead of discarding them.",
        )
        parser.add_argument(
            "--local-only",
            action="store_true",
            help="Force local disk media storage (backend/media/) and skip S3/HLS uploads for local preview.",
        )

    def handle(self, *args, **options):
        target_limit = max(1, int(options["limit"]))
        max_candidates = max(target_limit, int(options["max_candidates"]))
        dry_run = bool(options["dry_run"])
        discard_rejected = not bool(options["keep_rejected"])
        local_only = bool(options["local_only"])
        creator_email = str(options["creator_email"] or "").strip()
        creator_username = str(options["creator_username"])

        topics_by_slug = dict(Topic.objects.values_list("slug", "name"))
        if not topics_by_slug:
            self.stderr.write(
                self.style.ERROR("No Topic records found in DB. Seed topics first.")
            )
            return

        self.stdout.write(
            f"Searching Internet Archive for short (15s–180s) Islamic MP4 clips "
            f"(target={target_limit}, max_candidates={max_candidates})..."
        )
        candidates = search_archive_candidates(max_candidates=max_candidates)
        self.stdout.write(f"Found {len(candidates)} candidate MP4 clip(s).\n")

        if dry_run:
            for idx, c in enumerate(candidates[:target_limit], start=1):
                size_mb = c.size_bytes / (1024 * 1024) if c.size_bytes else 0
                self.stdout.write(
                    f"  {idx}. [{c.query_hint}] {c.raw_title} "
                    f"({c.duration_seconds}s, {size_mb:.1f} MB) — {c.source_page_url}"
                )
            self.stdout.write(self.style.SUCCESS("\nDry run complete (nothing downloaded)."))
            return

        creator = get_or_create_curated_creator(
            creator_username, email=creator_email
        )
        self.stdout.write(
            f"Posting approved clips under: {creator.username} ({creator.email})"
        )
        approved = 0
        counts: dict[str, int] = {}

        def _run_ingestion():
            nonlocal approved
            for idx, candidate in enumerate(candidates, start=1):
                if approved >= target_limit:
                    break
                self.stdout.write(
                    f"[{idx}/{len(candidates)}] Inspecting {candidate.identifier} "
                    f"({candidate.duration_seconds}s): {candidate.raw_title}"
                )
                status, detail = ingest_single_candidate(
                    candidate,
                    creator=creator,
                    topics_by_slug=topics_by_slug,
                    discard_rejected=discard_rejected,
                )
                counts[status] = counts.get(status, 0) + 1
                if status == "approved":
                    approved += 1
                    self.stdout.write(self.style.SUCCESS(f"  ✓ {detail}"))
                else:
                    self.stdout.write(f"  – {status}: {detail}")

        if local_only:
            from django.core.files import storage as django_storage

            self.stdout.write(
                self.style.WARNING(
                    "LOCAL-ONLY MODE: Saving media to backend/media/ (S3 & CloudFront untouched)."
                )
            )
            local_storages = {
                **settings.STORAGES,
                "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            }
            with override_settings(
                STORAGES=local_storages,
                S3_STORAGE_ENABLED=False,
                BARAKAH_HLS_ENABLED=False,
            ):
                prev_wrapped = django_storage.default_storage._wrapped
                django_storage.default_storage._wrapped = FileSystemStorage(
                    location=str(settings.MEDIA_ROOT),
                    base_url=settings.MEDIA_URL,
                )
                try:
                    _run_ingestion()
                finally:
                    django_storage.default_storage._wrapped = prev_wrapped
        else:
            _run_ingestion()

        self.stdout.write(
            self.style.SUCCESS(
                f"\nIngestion complete: {approved}/{target_limit} clip(s) approved & published. "
                f"Summary: {counts}"
            )
        )
