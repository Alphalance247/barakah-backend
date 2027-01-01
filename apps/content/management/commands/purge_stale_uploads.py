"""
Reclaim quarantine storage from uploads that will never be published.

Barakah has no Celery or cron worker -- background work is `transaction.on_commit`
plus daemon threads -- so this is written to be run on a schedule by whatever
scheduler is available (Railway cron, a manual run, or a deploy hook). It is
idempotent and safe to run as often as you like.

Two kinds of dead weight accumulate:

1. ORPHANS -- `UPLOADED` rows whose file was accepted into quarantine but never
   attached to a submission. Mostly abandoned drafts, and carousels that failed
   partway through. These were never cleaned up by anything, and until the
   daily counter learned to skip `PURGED` they also locked the uploader out of
   their own quota for 24 hours.

2. FINALLY REJECTED -- `ATTACHED` rows on a clip that was finally rejected or
   removed and can no longer be appealed: the appeal window has passed, the
   appeal was refused, or the reason allows none. These files are kept until
   this command runs, so it must be scheduled for them to be deleted.

    python manage.py purge_stale_uploads --dry-run
    python manage.py purge_stale_uploads --orphan-hours 48
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.content.models import Clip, ClipUploadAttachment, UploadedMedia
from apps.moderation.appeals import NON_APPEALABLE_CODES, appeal_window
from apps.moderation.models import Appeal
from apps.moderation.services import purge_quarantined_media

DEFAULT_ORPHAN_HOURS = 48

FINAL_REJECTION_STATUSES = (
    Clip.VerificationStatus.REJECTED,
    Clip.VerificationStatus.REMOVED,
)


class Command(BaseCommand):
    help = "Purge quarantined uploads that are orphaned or belong to finally-rejected clips."

    def add_arguments(self, parser):
        parser.add_argument(
            "--orphan-hours",
            type=int,
            default=DEFAULT_ORPHAN_HOURS,
            help=(
                "How long an UPLOADED file may sit unattached before it counts "
                f"as abandoned. Default {DEFAULT_ORPHAN_HOURS}h. Keep this "
                "comfortably longer than a slow upload session."
            ),
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be purged without deleting anything.",
        )

    def handle(self, *args, **options):
        orphan_hours = max(1, int(options["orphan_hours"]))
        dry_run = options["dry_run"]
        cutoff = timezone.now() - timedelta(hours=orphan_hours)

        # 1. Orphans: uploaded, never attached to any clip, past the grace window.
        attached_ids = ClipUploadAttachment.objects.values_list("media_id", flat=True)
        orphans = list(
            UploadedMedia.objects.filter(
                status=UploadedMedia.Status.UPLOADED,
                created_at__lt=cutoff,
            ).exclude(id__in=attached_ids)
        )

        # 2. Attachments of clips that will never be published.
        closed_clips = (
            Clip.all_objects.filter(
                verification_status__in=FINAL_REJECTION_STATUSES,
                rejection_final=True,
            )
            .annotate(decided_at=Coalesce("rejection_final_at", "updated_at"))
            .filter(
                Q(decided_at__lt=timezone.now() - appeal_window())
                | Q(rejection_code__in=NON_APPEALABLE_CODES)
                | Q(appeal__status=Appeal.Status.UPHELD)
            )
        )
        rejected = list(
            UploadedMedia.objects.filter(
                status=UploadedMedia.Status.ATTACHED,
                clip_attachments__clip__in=closed_clips,
            ).distinct()
        )

        orphan_bytes = sum(u.size_bytes or 0 for u in orphans)
        rejected_bytes = sum(u.size_bytes or 0 for u in rejected)

        label_orphans = f"orphaned (unattached > {orphan_hours}h)"
        width = max(len(label_orphans), len("finally rejected"))
        self.stdout.write(
            f"  {label_orphans:<{width}}  "
            f"{len(orphans)} file(s), {_human_bytes(orphan_bytes)}"
        )
        self.stdout.write(
            f"  {'finally rejected':<{width}}  "
            f"{len(rejected)} file(s), {_human_bytes(rejected_bytes)}"
        )

        if dry_run:
            self.stdout.write("")
            self.stdout.write(
                self.style.WARNING(
                    f"Dry run: nothing deleted. {len(orphans) + len(rejected)} file(s), "
                    f"{_human_bytes(orphan_bytes + rejected_bytes)} would be reclaimed."
                )
            )
            return

        purged = purge_quarantined_media(orphans, reason="orphaned upload")
        purged += purge_quarantined_media(rejected, reason="clip finally rejected")

        self.stdout.write("")
        self.stdout.write(
            self.style.SUCCESS(
                f"Purged {purged} quarantined file(s), reclaiming "
                f"{_human_bytes(orphan_bytes + rejected_bytes)}."
            )
        )


def _human_bytes(num: int) -> str:
    value = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"
