"""
User-facing moderation copy, plain-language progress steps (R-2),
and structured rejection feedback builder (R-3).
Never exposes raw AI wording, internal model names, thresholds, or scores to uploaders.
"""
from django.utils import timezone

REASON_HEADLINES: dict[str, str] = {
    "NOT_ISLAMIC": "This doesn't appear to be strictly Islamic content. Barakah only hosts beneficial Islamic reminders, lectures, and Islamic graphics.",
    "MUSIC": "This clip contains a song or musical instruments, which our guidelines don't allow.",
    "IMMODEST": "This content doesn't meet our modesty guidelines.",
    "PROFANITY": "This content contains language that isn't allowed on Barakah.",
    "NUDITY": "This content shows nudity or sexual content, which isn't allowed on Barakah.",
    "GORE": "This content shows graphic violence or injury, which isn't allowed on Barakah.",
    "HATE": "This content demeans people for their race, ethnicity or nationality.",
    "MOCKERY": "This content mocks or disrespects Allah, the Prophets, the Quran or Islamic rites.",
    "EXTREMISM": "This content promotes violence or extremism.",
    "TAKFIR": "This content declares Muslims to be disbelievers or insults other Muslims' scholars or groups.",
    "HARAM_PROMO": "This content promotes something forbidden in Islam, such as alcohol, gambling or interest-based finance.",
    "SPAM": "This looks like a commercial advertisement or spam.",
    "DUPLICATE_REJECTED": "This content was previously reviewed and isn't allowed on Barakah.",
    "TECHNICAL": "We couldn't process this file. Please check the format and try again.",
}

REASON_FIX_TEXT: dict[str, str] = {
    "NOT_ISLAMIC": "Share strictly Islamic-integrated reminders, Quran/Hadith graphics, or beneficial Islamic talks. Generic secular motivation or unrelated photos aren't permitted.",
    "MUSIC": "Remove songs or musical instruments (including beats or synths). Beneficial Islamic speech, Quran recitation, and gentle wordless background humming are welcome.",
    "IMMODEST": "Use footage or images where everyone is dressed according to our modesty guidelines, or crop or blur the part that doesn't.",
    "PROFANITY": "Remove the language from the audio, on-screen text or caption.",
    "SPAM": "Remove commercial ads, external sales links, or phone numbers. Normal Islamic creator handles and reminders to share are fine.",
    "HARAM_PROMO": "Remove the promotion of the forbidden product or service.",
    "NUDITY": "Content like this can't be posted on Barakah. Please read our community guidelines before uploading again.",
    "GORE": "Content like this can't be posted on Barakah. Please read our community guidelines before uploading again.",
    "HATE": "Content like this can't be posted on Barakah. Please read our community guidelines before uploading again.",
    "MOCKERY": "Content like this can't be posted on Barakah. Please read our community guidelines before uploading again.",
    "EXTREMISM": "Content like this can't be posted on Barakah. Please read our community guidelines before uploading again.",
    "TAKFIR": "Content like this can't be posted on Barakah. Please read our community guidelines before uploading again.",
    "DUPLICATE_REJECTED": "This exact file was already reviewed and isn't allowed. Uploading it again won't change the decision.",
    "TECHNICAL": "Please re-export or choose a supported MP4/MOV/WebM video or JPEG/PNG/WebP image and try again.",
}

PRESET_REVIEWER_NOTES: dict[str, list[str]] = {
    "MUSIC": [
        "A song or musical instruments are audible in this clip.",
        "This clip is primarily a song or includes unsupported musical accompaniment.",
    ],
    "IMMODEST": [
        "Clothing shown in the footage does not meet our modesty guidelines.",
        "One or more images do not meet our modesty guidelines.",
    ],
    "NOT_ISLAMIC": [
        "This upload does not include a clear Islamic reminder, teaching, or context.",
    ],
    "PROFANITY": [
        "Inappropriate language appears in the caption or audio.",
    ],
    "SPAM": [
        "Commercial advertising, scam copy, or unsolicited sales links/phone numbers were detected.",
    ],
}

HARD_VIOLATION_CODES = frozenset(
    {"NUDITY", "GORE", "MOCKERY", "EXTREMISM", "HATE", "TAKFIR"}
)

VALID_REASON_CODES = frozenset(REASON_HEADLINES.keys())
VALID_REJECTION_PARTS = frozenset({"VISUALS", "AUDIO", "CAPTION", "IMAGE", "FILE"})

STEP_ORDER = (
    "uploading",
    "file_check",
    "safety_check",
    "content_review",
    "finalising",
)

# Conservative rolling median estimates in seconds per verification step (R-2)
STEP_MEDIAN_SECONDS: dict[str, int] = {
    "uploading": 5,
    "file_check": 6,
    "safety_check": 4,
    "content_review": 15,
    "finalising": 3,
}


def build_progress_steps(is_image_post: bool, current_step: str, status: str) -> list[dict]:
    """Builds the ordered plain-language step list for the 'Checking your upload' screen (R-2)."""
    defs = [
        ("uploading", "Uploading", "Sending your file securely."),
        (
            "file_check",
            "Checking the file",
            "Making sure the file opens properly and is a supported image."
            if is_image_post
            else "Making sure the file plays properly and is the right length.",
        ),
        (
            "safety_check",
            "Safety check",
            "Checking it against content that isn't allowed.",
        ),
        (
            "content_review",
            "Reviewing the content",
            "Looking at your image(s) to make sure they're Islamic and follow our guidelines."
            if is_image_post
            else "Looking at the visuals and listening to the audio to make sure it's Islamic and follows our guidelines.",
        ),
        ("finalising", "Final checks", "Almost done."),
    ]

    terminal_statuses = {
        "APPROVED",
        "NEEDS_REVIEW",
        "AUTO_REJECTED",
        "REJECTED",
        "REMOVED",
    }
    all_done = status in terminal_statuses
    current_idx = STEP_ORDER.index(current_step) if current_step in STEP_ORDER else 1

    steps: list[dict] = []
    for idx, (key, label, desc) in enumerate(defs):
        if all_done:
            state = "done"
        elif status == "DRAFT" and key == "file_check":
            state = "error"
        elif idx < current_idx:
            state = "done"
        elif idx == current_idx:
            state = "active"
        else:
            state = "pending"
        steps.append(
            {
                "key": key,
                "label": label,
                "description": desc,
                "state": state,
                "median_seconds": STEP_MEDIAN_SECONDS.get(key, 10),
            }
        )
    return steps


def estimate_remaining_seconds(current_step: str, status: str) -> int:
    if status != "PROCESSING":
        return 0
    idx = STEP_ORDER.index(current_step) if current_step in STEP_ORDER else 1
    return sum(STEP_MEDIAN_SECONDS.get(s, 5) for s in STEP_ORDER[idx:])


def format_part_label(part: str, media_index: int | None, media_count: int) -> str:
    clean = (part or "").upper()
    if clean == "AUDIO":
        return "In the audio"
    if clean == "VISUALS":
        return "In the video"
    if clean == "CAPTION":
        return "In your caption"
    if clean == "IMAGE":
        if media_index is not None and media_count > 1:
            return f"In image {media_index + 1} of {media_count}"
        return "In your image"
    if clean == "FILE":
        return "In the uploaded file"
    return "In your upload"


def format_timestamp_mmss(at_ms: int | None) -> str:
    if at_ms is None or at_ms < 0:
        return ""
    total_secs = int(at_ms // 1000)
    return f"{total_secs // 60}:{total_secs % 60:02d}"


def build_rejection_feedback(
    clip,
    *,
    preview_url: str = "",
) -> dict | None:
    """
    Constructs the R-3 structured rejection payload for AUTO_REJECTED, REJECTED, or REMOVED clips.
    Never exposes raw AI output or internal moderation notes.
    """
    if clip.verification_status not in ("AUTO_REJECTED", "REJECTED", "REMOVED"):
        if clip.verification_status == "DRAFT" and clip.rejection_code == "TECHNICAL":
            return {
                "code": "TECHNICAL",
                "final": True,
                "headline": REASON_HEADLINES["TECHNICAL"],
                "part": "FILE",
                "part_label": "In the uploaded file",
                "media_index": None,
                "at_ms": None,
                "at_label": "",
                "note": clip.rejection_note or "",
                "fix": REASON_FIX_TEXT["TECHNICAL"],
                "guideline_url": "/guidelines#technical",
                "strike": None,
                "can_appeal": False,
                "appeal_status": None,
                "preview_url": "",
            }
        return None

    from apps.moderation.appeals import appeal_block_reason, appeal_deadline
    from apps.moderation.models import Appeal, Strike

    code = (clip.rejection_code or "NOT_ISLAMIC").upper()
    headline = REASON_HEADLINES.get(code, REASON_HEADLINES["NOT_ISLAMIC"])
    fix = REASON_FIX_TEXT.get(code, REASON_FIX_TEXT["NOT_ISLAMIC"])
    is_final = bool(clip.rejection_final and clip.verification_status in ("REJECTED", "REMOVED"))

    media_count = clip.upload_attachments.count()
    part = (clip.rejection_part or "").upper() or (
        "IMAGE" if clip.format == "POST" else "VISUALS"
    )
    part_label = format_part_label(part, clip.rejection_media_index, media_count)
    at_ms = clip.rejection_at_ms
    at_label = f"Around {format_timestamp_mmss(at_ms)}" if at_ms is not None else ""

    strike_payload = None
    if is_final:
        clip_strike = Strike.objects.filter(
            clip=clip, user=clip.creator, revoked=False
        ).first()
        if clip_strike:
            active_strikes = Strike.objects.filter(
                user=clip.creator,
                revoked=False,
                expires_at__gt=timezone.now(),
            ).count()
            strike_payload = {
                "given": True,
                "active_strikes": active_strikes,
                "expires_at": clip_strike.expires_at.isoformat(),
                "notice": (
                    "This counts as 1 strike. Strikes expire after 90 days. "
                    "With 2 active strikes, uploads are temporarily paused."
                ),
            }

    existing_appeal = Appeal.objects.filter(clip=clip).first()
    can_appeal = is_final and appeal_block_reason(clip, timezone.now()) is None

    return {
        "code": code,
        "final": is_final,
        "headline": headline,
        "part": part,
        "part_label": part_label,
        "media_index": clip.rejection_media_index,
        "at_ms": at_ms,
        "at_label": at_label,
        "note": (clip.rejection_note or "").strip() if is_final else "",
        "fix": fix,
        "guideline_url": f"/guidelines#{code.lower()}",
        "strike": strike_payload,
        "can_appeal": can_appeal,
        "appeal_deadline": appeal_deadline(clip).isoformat() if can_appeal else None,
        "appeal_status": existing_appeal.status if existing_appeal else None,
        "preview_url": preview_url,
    }
