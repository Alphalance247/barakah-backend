"""Re-queues media work that a restart interrupted. Runs once at ASGI startup."""
from datetime import timedelta
import logging

from django.conf import settings
from django.utils import timezone

from apps.content.models import Clip
from apps.moderation.media import enqueue_hls_packaging
from apps.moderation.models import ModerationRun
from apps.moderation.services import send_to_review
from apps.moderation.tasks import enqueue_verification

logger = logging.getLogger(__name__)

# A clip that keeps killing the process must not be retried forever
MAX_ATTEMPTS = 3


def recover_interrupted_jobs() -> None:
    stuck = Clip.all_objects.filter(
        verification_status=Clip.VerificationStatus.PROCESSING
    ).order_by("created_at")
    for clip in stuck:
        if ModerationRun.objects.filter(clip=clip).count() >= MAX_ATTEMPTS:
            send_to_review(
                clip, reviewer_note="Automated checks did not finish after repeated attempts."
            )
        else:
            logger.info("Re-queueing interrupted verification for clip %s", clip.id)
            enqueue_verification(str(clip.id))

    if getattr(settings, "BARAKAH_HLS_ENABLED", True):
        missing_hls = (
            Clip.objects.filter(
                verification_status=Clip.VerificationStatus.APPROVED,
                hls_manifest_url="",
                published_at__gte=timezone.now() - timedelta(hours=24),
            )
            .exclude(video_file="")
            .exclude(video_file__isnull=True)
        )
        for clip_id in missing_hls.values_list("id", flat=True):
            enqueue_hls_packaging(str(clip_id))
