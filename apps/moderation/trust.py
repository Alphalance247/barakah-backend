"""
Internal user trust levels, daily upload limits, spot-check rates, and report weights (§6.6, §6.7).
Trust levels are strictly internal and are never displayed as public badges.
"""
from datetime import timedelta
from decimal import Decimal
import random
from django.utils import timezone
from apps.accounts.models import User

# ---------------------------------------------------------------------------
# Daily limits
#
# There are TWO distinct limits, because a user and the storage layer count
# different things. A carousel is one post to the person making it, but ten
# files to `/upload-media`. Enforcing a single counter in units of files meant
# one 10-image carousel consumed an entire day's allowance, and a user with any
# prior upload got a 429 partway through posting it.
#
#   * POST limit  - the product rule, enforced in `/content/submit`, counted in
#                   Clip rows. This is the number a person actually experiences.
#   * UPLOAD limit - an abuse ceiling, enforced in `/upload-media`, counted in
#                   files. Deliberately generous: it exists to stop someone
#                   pumping bytes into quarantine storage, not to limit posting.
#                   Sized to cover a full day of max-size carousels plus
#                   headroom for retries and swapped-out images.
# ---------------------------------------------------------------------------

MAX_CAROUSEL_IMAGES = 10

DEFAULT_DAILY_POST_LIMIT = 5

DAILY_POST_LIMITS: dict[str, int] = {
    User.TrustLevel.RESTRICTED: 3,
    User.TrustLevel.NEW: 5,
    User.TrustLevel.TRUSTED: 10,
    User.TrustLevel.SUSPENDED: 0,
}

DEFAULT_DAILY_UPLOAD_LIMIT = 70

DAILY_UPLOAD_LIMITS: dict[str, int] = {
    User.TrustLevel.RESTRICTED: 45,   # 3 posts x 10 images + headroom
    User.TrustLevel.NEW: 70,          # 5 posts x 10 images + headroom
    User.TrustLevel.TRUSTED: 120,     # 10 posts x 10 images + headroom
    User.TrustLevel.SUSPENDED: 0,
}

SPOT_CHECK_RATES: dict[str, float] = {
    User.TrustLevel.RESTRICTED: 0.0,
    User.TrustLevel.NEW: 0.20,
    User.TrustLevel.TRUSTED: 0.03,
    User.TrustLevel.SUSPENDED: 0.0,
}


def get_active_strikes_count(user: User) -> int:
    from apps.moderation.models import Strike

    return Strike.objects.filter(
        user=user,
        revoked=False,
        expires_at__gt=timezone.now(),
    ).count()


def get_daily_upload_limit(user: User) -> int:
    """Files per 24h. An abuse ceiling, not the posting rule — see module notes."""
    if user.is_staff or user.is_superuser:
        return 500
    return DAILY_UPLOAD_LIMITS.get(user.trust_level, DEFAULT_DAILY_UPLOAD_LIMIT)


def get_daily_post_limit(user: User) -> int:
    """Posts per 24h. The rule a person actually experiences."""
    if user.is_staff or user.is_superuser:
        return 100
    return DAILY_POST_LIMITS.get(user.trust_level, DEFAULT_DAILY_POST_LIMIT)


def count_uploads_last_24h(user: User) -> int:
    """
    Files sent to quarantine in the last 24h.

    PURGED rows are excluded: those files no longer exist in storage, so holding
    them against the ceiling would punish a user for an abandoned or cleaned-up
    upload. Without this, a carousel that failed partway through left orphans
    that kept the user locked out for a full day, and every retry made it worse.
    """
    from apps.content.models import UploadedMedia

    cutoff = timezone.now() - timedelta(hours=24)
    return (
        UploadedMedia.objects.filter(owner=user, created_at__gte=cutoff)
        .exclude(status=UploadedMedia.Status.PURGED)
        # Rejected files are kept for appeals, which is no reason to charge for them
        .exclude(clip_attachments__clip__rejection_final=True)
        .count()
    )


def count_posts_last_24h(user: User) -> int:
    """
    Submissions created in the last 24h, whatever their verification outcome.

    Rejected posts still count. Not counting them would make rejection a free
    retry and hand spammers an unbounded budget; the limit is per-day, so an
    honest mistake costs a slot until tomorrow and nothing more. DRAFTs are
    excluded because they were never submitted.

    Deleted posts also still count (hence `all_objects`): if deleting freed the
    slot, the daily limit could be sidestepped indefinitely by posting and
    deleting in a loop.
    """
    from apps.content.models import Clip

    cutoff = timezone.now() - timedelta(hours=24)
    return (
        Clip.all_objects.filter(creator=user, created_at__gte=cutoff)
        .exclude(verification_status=Clip.VerificationStatus.DRAFT)
        .count()
    )


def compute_report_weight(reporter: User) -> Decimal:
    if reporter.trust_level == User.TrustLevel.TRUSTED or reporter.is_staff:
        return Decimal("1.50")
    if reporter.date_joined > timezone.now() - timedelta(days=7):
        return Decimal("0.50")
    return Decimal("1.00")


def should_sample_spot_check(user: User) -> bool:
    rate = SPOT_CHECK_RATES.get(user.trust_level, 0.20)
    if rate <= 0:
        return False
    return random.random() < rate


def refresh_user_trust_level(user: User) -> str:
    """Recomputes and persists the user's internal trust level based on strikes and history."""
    from apps.moderation.models import Strike

    now = timezone.now()
    active_strikes = Strike.objects.filter(
        user=user, revoked=False, expires_at__gt=now
    )
    strike_count = active_strikes.count()
    has_severe = active_strikes.filter(reason_code__in=("EXTREMISM", "CSAM")).exists()

    if has_severe or strike_count >= 2:
        next_level = User.TrustLevel.SUSPENDED
    elif strike_count == 1:
        next_level = User.TrustLevel.RESTRICTED
    elif (
        user.approved_uploads >= 10
        and user.date_joined <= now - timedelta(days=14)
    ):
        next_level = User.TrustLevel.TRUSTED
    else:
        next_level = User.TrustLevel.NEW

    if user.trust_level != next_level:
        user.trust_level = next_level
        User.objects.filter(id=user.id).update(trust_level=next_level)
    return next_level
