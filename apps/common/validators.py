"""Domain validators for Barakah (180s / 3-minute clip limit & respectful discourse filter)."""
import re
import uuid
from django.conf import settings
from django.core.exceptions import ValidationError


MAX_AVATAR_URL_LENGTH = 1000


def parse_uuid_or_none(raw: str | uuid.UUID | None) -> uuid.UUID | None:
    """Safely parses a UUID string, returning None instead of raising ValueError/ValidationError."""
    if isinstance(raw, uuid.UUID):
        return raw
    if not raw or not isinstance(raw, str):
        return None
    try:
        return uuid.UUID(raw.strip())
    except (ValueError, TypeError, AttributeError):
        return None


def clean_avatar_url(url: str | None) -> str:
    """
    Sanitizes stored avatar URLs for API output: strips legacy base64 `data:` blobs
    and expired mockup URLs so inline image payloads are never serialized in feeds/comments.
    """
    clean = (url or "").strip()
    if not clean:
        return ""
    lowered = clean.lower()
    if lowered.startswith("data:") or "lh3.googleusercontent.com/aida-public" in lowered:
        return ""
    if not (lowered.startswith("https://") or lowered.startswith("http://")):
        return ""
    if len(clean) > MAX_AVATAR_URL_LENGTH:
        return ""
    return clean

BLOCKED_PROFANITY_TERMS = (
    "fuck",
    "fucker",
    "fucking",
    "motherfucker",
    "shit",
    "bullshit",
    "shitty",
    "bitch",
    "bitches",
    "bastard",
    "asshole",
    "dumbass",
    "jackass",
    "dick",
    "dickhead",
    "cock",
    "pussy",
    "cunt",
    "slut",
    "whore",
    "faggot",
    "nigger",
    "nigga",
    "retard",
    "retarded",
    "kys",
    "stfu",
    "wtf",
    "idiot",
    "moron",
    "imbecile",
    "scumbag",
    "trash",
)

_LEET_TABLE = str.maketrans(
    {
        "0": "o",
        "1": "i",
        "3": "e",
        "4": "a",
        "5": "s",
        "7": "t",
        "@": "a",
        "$": "s",
        "!": "i",
    }
)

_MASK_PATTERN = re.compile(r"([a-z])[*_.-]+(?=[a-z])")
_MASKED_VOWEL_REGEX = re.compile(
    r"\b(?:f[*_@#$!]+ck|sh[*_@#$!]+t|b[*_@#$!]+tch|a[*_@#$!]+shole|c[*_@#$!]+nt|d[*_@#$!]+ck)\b",
    re.IGNORECASE,
)
_BLOCKED_REGEX = re.compile(
    r"\b(?:" + "|".join(re.escape(term) for term in BLOCKED_PROFANITY_TERMS) + r")\b",
    re.IGNORECASE,
)


MAX_UPLOAD_FILE_BYTES = 100 * 1024 * 1024  # 100 MB (normalized/compressed on upload)
MAX_AVATAR_FILE_BYTES = 5 * 1024 * 1024  # 5 MB

MAX_IMAGE_PIXELS = 50_000_000  # a 20 KB PNG can otherwise decode to hundreds of MB

# Content types derived from the validated bytes; the client's header is never trusted
SAFE_CONTENT_TYPES = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

ALLOWED_IMAGE_FORMATS = {
    "JPEG": ".jpg",
    "PNG": ".png",
    "WEBP": ".webp",
    "GIF": ".gif",
}


def _detect_video_extension(header: bytes) -> str | None:
    """Detects allowed video containers strictly from real magic bytes (never filename/MIME)."""
    if len(header) >= 12 and header[4:8] == b"ftyp":
        brand = header[8:12]
        if brand == b"qt  ":
            return ".mov"
        return ".mp4"
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return ".webm"
    return None


def validate_uploaded_media(
    file,
    *,
    allowed_kinds: tuple[str, ...] = ("image", "video"),
    max_bytes: int = MAX_UPLOAD_FILE_BYTES,
) -> tuple[str, str]:
    """
    Validates an uploaded file's byte size and REAL binary contents (Pillow decode for images,
    container magic bytes for videos) rather than trusting the filename or browser Content-Type.
    Returns `(media_kind, canonical_extension)` and rewinds `file` to byte 0.
    """
    size = getattr(file, "size", None)
    if size is not None and size > max_bytes:
        max_mb = max_bytes // (1024 * 1024)
        raise ValidationError(f"File must be {max_mb} MB or smaller.")
    if size is not None and size <= 0:
        raise ValidationError("Uploaded file is empty.")

    try:
        file.seek(0)
        header = file.read(32)
        file.seek(0)
    except Exception as exc:
        raise ValidationError("Could not read uploaded file contents.") from exc

    # 1. Check video containers by magic bytes
    if "video" in allowed_kinds:
        video_ext = _detect_video_extension(header)
        if video_ext:
            return "video", video_ext

    # 2. Check images by decoding with Pillow
    if "image" in allowed_kinds:
        try:
            from PIL import Image

            file.seek(0)
            with Image.open(file) as img:
                if img.width * img.height > MAX_IMAGE_PIXELS:
                    raise ValidationError("Image dimensions are too large (50 megapixels max).")
                img.verify()
                fmt = (img.format or "").upper()
            file.seek(0)
            if fmt in ALLOWED_IMAGE_FORMATS:
                return "image", ALLOWED_IMAGE_FORMATS[fmt]
        except ValidationError:
            raise
        except Exception:
            try:
                file.seek(0)
            except Exception:
                pass

    allowed_desc = " or ".join(
        "JPEG/PNG/WebP/GIF images" if k == "image" else "MP4/MOV/WebM videos"
        for k in allowed_kinds
    )
    raise ValidationError(
        f"Unsupported or corrupted file contents. Please upload {allowed_desc}."
    )


def validate_upload_file_size(file) -> None:
    """Django model field validator enforcing <= 50 MB and valid real image/video contents."""
    validate_uploaded_media(file, allowed_kinds=("image", "video"), max_bytes=MAX_UPLOAD_FILE_BYTES)


def validate_clip_duration(value: int) -> None:
    """Enforces Barakah's 3-minute (180 seconds) cap on vertical Reels."""
    max_seconds = getattr(settings, "BARAKAH_MAX_CLIP_DURATION_SECONDS", 180)
    if value <= 0:
        raise ValidationError("Clip duration must be greater than 0 seconds.")
    if value > max_seconds:
        mins, secs = divmod(int(max_seconds), 60)
        raise ValidationError(
            f"Short clips cannot exceed {max_seconds} seconds ({mins:02d}:{secs:02d})."
        )


def _normalize_for_moderation(text: str) -> str:
    lowered = text.lower().translate(_LEET_TABLE)
    return _MASK_PATTERN.sub(r"\1", lowered)


def contains_profanity(text: str) -> bool:
    """Checks whether a comment contains blocked profanity or abusive terms using word boundaries."""
    if not text or not text.strip():
        return False
    normalized = _normalize_for_moderation(text)
    return bool(
        _BLOCKED_REGEX.search(normalized)
        or _BLOCKED_REGEX.search(text)
        or _MASKED_VOWEL_REGEX.search(text)
    )
