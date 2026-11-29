"""Domain validators for Barakah (120s / 2-minute clip limit & respectful discourse filter)."""
from django.conf import settings
from django.core.exceptions import ValidationError

BLOCKED_PROFANITY_TERMS = {
    "idiot",
    "stupid",
    "hate",
    "curse",
    "damn",
    "fool",
}


def validate_clip_duration(value: int) -> None:
    """Enforces Barakah's 2-minute (120 seconds) cap on vertical Reels."""
    max_seconds = getattr(settings, "BARAKAH_MAX_CLIP_DURATION_SECONDS", 120)
    if value <= 0:
        raise ValidationError("Clip duration must be greater than 0 seconds.")
    if value > max_seconds:
        raise ValidationError(
            f"Short clips cannot exceed {max_seconds} seconds (02:00)."
        )


def contains_profanity(text: str) -> bool:
    """Checks whether a comment contains blocked profanity terms."""
    lowered = text.lower()
    return any(term in lowered for term in BLOCKED_PROFANITY_TERMS)
