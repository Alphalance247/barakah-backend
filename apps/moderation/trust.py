"""
Internal user trust levels, daily upload limits, spot-check rates, and report weights (§6.6, §6.7).
Trust levels are strictly internal and are never displayed as public badges.
"""
from datetime import timedelta
from decimal import Decimal
import random
from django.utils import timezone
from apps.accounts.models import User

DEFAULT_DAILY_UPLOAD_LIMIT = 10

DAILY_UPLOAD_LIMITS: dict[str, int] = {
    User.TrustLevel.RESTRICTED: DEFAULT_DAILY_UPLOAD_LIMIT,
    User.TrustLevel.NEW: DEFAULT_DAILY_UPLOAD_LIMIT,
    User.TrustLevel.TRUSTED: DEFAULT_DAILY_UPLOAD_LIMIT,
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
    if user.is_staff or user.is_superuser:
        return 100
    return DAILY_UPLOAD_LIMITS.get(user.trust_level, DEFAULT_DAILY_UPLOAD_LIMIT)


def count_uploads_last_24h(user: User) -> int:
    from apps.content.models import UploadedMedia

    cutoff = timezone.now() - timedelta(hours=24)
    return UploadedMedia.objects.filter(owner=user, created_at__gte=cutoff).count()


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
