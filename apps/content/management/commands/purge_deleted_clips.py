"""
Permanently destroy posts whose creator deleted them more than the grace period ago.

`DELETE /content/clips/{id}` is a soft delete: the post vanishes from every
surface at once, but the row and its media are kept so the creator can undo a
mistake. This command is what makes that window finite -- without it, deleted
content would be invisible but retained forever, which is the wrong answer to
someone asking us to remove their data.

Like `purge_stale_uploads`, this is written to be run on a schedule by whatever
scheduler is available (Railway cron, a deploy hook, or by hand), because the
project has no Celery worker. It is idempotent.

    python manage.py purge_deleted_clips --dry-run
    python manage.py purge_deleted_clips --grace-days 30
"""
from datetime import timedelta
import logging

from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from apps.content.api import CLIP_DELETE_GRACE_DAYS
from apps.content.models import Clip, ClipMediaAsset, ClipUploadAttachment
from apps.moderation.services import purge_quarantined_media

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Permanently delete creator-removed posts past their restore window."

    def add_arguments(self, parser):
        parser.add_argument(
            "--grace-days",
            type=int,
            default=CLIP_DELETE_GRACE_DAYS,
            help=(
                "How long a deleted post stays restorable. Default "
                f"{CLIP_DELETE_GRACE_DAYS}. Must match the window the UI promises."
            ),
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be destroyed without deleting anything.",
        )

    def handle(self, *args, **options):
        grace_days = max(1, int(options["grace_days"]))
        dry_run = options["dry_run"]
        cutoff = timezone.now() - timedelta(days=grace_days)

        expired = list(
            Clip.all_objects.filter(
                deleted_at__isnull=False, deleted_at__lt=cutoff
            ).only("id", "title", "video_file", "poster_image", "deleted_at")
        )
        if not expired:
            self.stdout.write(
                self.style.SUCCESS(
                    f"Nothing to purge: no post has been deleted longer than {grace_days} days."
                )
            )
            return

        clip_ids = [c.id for c in expired]

        # Public storage keys this clip owns, minus anything another surviving
        # clip still points at. Mirrors the account-deletion sweep so a shared
        # poster is never pulled out from under a live post.
        candidate_keys: set[str] = set()
        for clip in expired:
            if clip.video_file and clip.video_file.name:
                candidate_keys.add(clip.video_file.name)
            if clip.poster_image and clip.poster_image.name:
                candidate_keys.add(clip.poster_image.name)
        for asset_name in ClipMediaAsset.objects.filter(
            clip_id__in=clip_ids
        ).values_list("file", flat=True):
            if asset_name:
                candidate_keys.add(asset_name)

        keys_to_delete: list[str] = []
        if candidate_keys:
            survivors = (
                set(
                    Clip.all_objects.exclude(id__in=clip_ids)
                    .filter(video_file__in=candidate_keys)
                    .values_list("video_file", flat=True)
                )
                | set(
                    Clip.all_objects.exclude(id__in=clip_ids)
                    .filter(poster_image__in=candidate_keys)
                    .values_list("poster_image", flat=True)
                )
                | set(
                    ClipMediaAsset.objects.exclude(clip_id__in=clip_ids)
                    .filter(file__in=candidate_keys)
                    .values_list("file", flat=True)
                )
            )
            keys_to_delete = sorted(candidate_keys - survivors)

        quarantined = [
            att.media
            for att in ClipUploadAttachment.objects.filter(
                clip_id__in=clip_ids
            ).select_related("media")
        ]

        self.stdout.write(f"  posts deleted before {cutoff.date()}: {len(expired)}")
        self.stdout.write(f"  public media objects:                {len(keys_to_delete)}")
        self.stdout.write(f"  quarantined files:                   {len(quarantined)}")

        if dry_run:
            self.stdout.write("")
            self.stdout.write(
                self.style.WARNING("Dry run: nothing deleted.")
            )
            for clip in expired[:10]:
                self.stdout.write(
                    f"    would destroy {clip.id}  {(clip.title or '')[:48]!r}"
                )
            if len(expired) > 10:
                self.stdout.write(f"    ... and {len(expired) - 10} more")
            return

        purge_quarantined_media(quarantined, reason="clip purged after delete window")

        with transaction.atomic():
            # Cascades media assets, attachments, likes, saves, reshares and
            # comments. Strikes and FingerprintDecisions are SET_NULL, so the
            # moderation record of this clip outlives the clip itself.
            deleted_rows, _ = Clip.all_objects.filter(id__in=clip_ids).delete()

        destroyed_keys = 0
        for storage_key in keys_to_delete:
            try:
                default_storage.delete(storage_key)
                destroyed_keys += 1
            except Exception:
                logger.warning(
                    "Could not delete public object %s while purging a deleted clip",
                    storage_key,
                    exc_info=True,
                )

        self.stdout.write("")
        self.stdout.write(
            self.style.SUCCESS(
                f"Purged {len(expired)} post(s) ({deleted_rows} row(s)) and "
                f"{destroyed_keys} public media object(s)."
            )
        )
