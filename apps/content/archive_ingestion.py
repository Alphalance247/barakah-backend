"""
Automated Internet Archive (archive.org) short Islamic clip ingestion service.

Discovers public-domain / open-license MP4 clips (15s–180s) covering Quran, Hadith,
Seerah, and short Islamic reminders, screens out social-media watermarks (TikTok,
Instagram Reels, etc.), generates clean titles/descriptions/topic tags via Gemini,
and routes every accepted video through Barakah's standard quarantine + moderation
pipeline (`verify_submission`).
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
import re
import tempfile
from typing import Iterable
from urllib.parse import quote

import requests
from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction

from apps.accounts.models import User
from apps.content.models import Clip, ClipUploadAttachment, Topic, UploadedMedia
from apps.moderation.media import (
    _run_ffprobe,
    compute_sha256,
    extract_video_poster_bytes,
)
from apps.moderation.models import FingerprintDecision
from apps.moderation.services import purge_quarantined_media, save_to_quarantine
from apps.moderation.tasks import verify_submission

logger = logging.getLogger(__name__)

ARCHIVE_SEARCH_URL = "https://archive.org/advancedsearch.php"
ARCHIVE_METADATA_URL = "https://archive.org/metadata/{identifier}"
ARCHIVE_DOWNLOAD_URL = "https://archive.org/download/{identifier}/{filename}"

USER_AGENT = "BarakahCuratedIngestion/1.0 (+https://barakah-i.vercel.app)"
MIN_DURATION_SECONDS = 15
MAX_DURATION_SECONDS = 180
MIN_FILE_BYTES = 200 * 1024  # 200 KB
MAX_FILE_BYTES = 65 * 1024 * 1024  # 65 MB

WATERMARK_TEXT_RE = re.compile(
    r"\b(tiktok|douyin|ig\s*reels|instagram\s*reels|reels\s*video|kwai|likee|snapchat|watermark)\b",
    re.IGNORECASE,
)

DEFAULT_ARCHIVE_QUERIES: tuple[tuple[str, str], ...] = (
    ("quran", 'mediatype:movies AND (subject:quran OR title:quran) AND (english OR recitation OR tafsir)'),
    ("hadith", 'mediatype:movies AND (subject:hadith OR subject:sunnah OR title:hadith) AND (english OR reminder OR lecture OR islam)'),
    ("seerah", 'mediatype:movies AND (subject:seerah OR title:seerah OR title:"prophet muhammad") AND (english OR lecture OR story)'),
    ("reminders", 'mediatype:movies AND (subject:"islamic reminder" OR title:"islamic reminder" OR subject:"islamic lecture" OR title:"short islamic")'),
)

TOPIC_KEYWORDS: dict[str, tuple[str, ...]] = {
    "quran": ("quran", "qur'an", "surah", "ayah", "tafsir", "recitation", "tilawah"),
    "hadith": ("hadith", "sunnah", "bukhari", "muslim", "narrated", "prophet said"),
    "seerah": ("seerah", "sirah", "prophet muhammad", "makkah", "madinah", "companions", "sahabah"),
    "duas": ("dua", "du'a", "dhikr", "adhkar", "istighfar", "supplication", "remembrance"),
    "prayer": ("salah", "salat", "prayer", "fajr", "maghrib", "sujood", "wudu"),
    "fasting": ("ramadan", "fasting", "sawm", "eid", "shawwal", "dhul hijjah"),
    "tazkiyah": ("tazkiyah", "heart", "soul", "sincerity", "ikhlas", "taqwa", "patience", "sabr", "tawakkul"),
    "character": ("akhlaq", "character", "kindness", "manners", "humility", "forgiveness", "honesty"),
    "family": ("family", "parents", "mother", "father", "marriage", "youth", "children"),
    "fiqh": ("fiqh", "halal", "haram", "zakat", "charity", "sadaqah", "ruling"),
    "heritage": ("history", "heritage", "andalus", "masjid", "jerusalem", "ummah"),
    "identity": ("identity", "modern", "muslim", "faith", "iman"),
}


@dataclass(frozen=True)
class ArchiveCandidate:
    identifier: str
    filename: str
    download_url: str
    source_page_url: str
    raw_title: str
    raw_description: str
    creator: str
    duration_seconds: int
    size_bytes: int
    query_hint: str


@dataclass(frozen=True)
class ScreeningResult:
    accepted: bool
    has_social_watermark: bool
    title: str
    description: str
    topic_slug: str
    speaker: str
    reason: str = ""


def parse_archive_duration(raw_length) -> int | None:
    """Parses Internet Archive `length` values like `'124.5'`, `'02:05'`, or `'00:01:45'`."""
    if raw_length is None:
        return None
    text = str(raw_length).strip()
    if not text:
        return None
    if ":" in text:
        parts = text.split(":")
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            return None
        if len(nums) == 2:
            return int(round(nums[0] * 60 + nums[1]))
        if len(nums) == 3:
            return int(round(nums[0] * 3600 + nums[1] * 60 + nums[2]))
        return None
    try:
        return int(round(float(text)))
    except ValueError:
        return None


def _flatten_meta_str(value) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return " ".join(str(v).strip() for v in value if v).strip()
    return str(value).strip()


def _strip_html(text: str) -> str:
    no_tags = re.sub(r"<[^>]+>", " ", text or "")
    return " ".join(no_tags.split()).strip()


def infer_topic_slug(text: str, valid_slugs: set[str], fallback: str = "tazkiyah") -> str:
    lowered = (text or "").lower()
    for slug, keywords in TOPIC_KEYWORDS.items():
        if slug in valid_slugs and any(kw in lowered for kw in keywords):
            return slug
    if fallback in valid_slugs:
        return fallback
    return next(iter(valid_slugs), "tazkiyah")


def select_best_mp4_file(files: list[dict]) -> dict | None:
    """Picks the best MP4 video file within the 15s–180s duration & size budget."""
    candidates: list[tuple[int, dict]] = []
    for f in files or []:
        name = str(f.get("name") or "").strip()
        fmt = str(f.get("format") or "").lower()
        if not name.lower().endswith(".mp4") and "mpeg4" not in fmt:
            continue
        if not name.lower().endswith(".mp4"):
            continue
        if WATERMARK_TEXT_RE.search(name):
            continue

        dur = parse_archive_duration(f.get("length"))
        if dur is None or dur < MIN_DURATION_SECONDS or dur > MAX_DURATION_SECONDS:
            continue

        try:
            size = int(f.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        if size and (size < MIN_FILE_BYTES or size > MAX_FILE_BYTES):
            continue

        # Prefer original / h.264 MP4 over tiny derivatives; prefer higher resolution/size up to 65MB
        is_original = str(f.get("source") or "").lower() == "original"
        score = (1000 if is_original else 500) + min(size // (1024 * 1024), 65)
        candidates.append((score, {**f, "_parsed_duration": dur, "_parsed_size": size}))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def search_archive_candidates(
    *,
    queries: Iterable[tuple[str, str]] = DEFAULT_ARCHIVE_QUERIES,
    rows_per_query: int = 25,
    max_candidates: int = 40,
    session: requests.Session | None = None,
) -> list[ArchiveCandidate]:
    """Queries Internet Archive API for short (15s–180s) MP4 Islamic video candidates."""
    http = session or requests.Session()
    http.headers.setdefault("User-Agent", USER_AGENT)

    query_list = list(queries)
    per_query_cap = max(3, (max_candidates + len(query_list) - 1) // max(1, len(query_list)))
    seen_identifiers: set[str] = set()
    buckets: list[list[ArchiveCandidate]] = []

    for query_hint, query_str in query_list:
        bucket: list[ArchiveCandidate] = []
        try:
            resp = http.get(
                ARCHIVE_SEARCH_URL,
                params={
                    "q": query_str,
                    "fl[]": ["identifier", "title", "description", "creator", "downloads"],
                    "sort[]": "downloads desc",
                    "rows": rows_per_query,
                    "page": 1,
                    "output": "json",
                },
                timeout=20,
            )
            resp.raise_for_status()
            docs = resp.json().get("response", {}).get("docs", [])
        except Exception as exc:
            logger.warning("Archive search failed for query '%s': %s", query_hint, exc)
            continue

        for doc in docs:
            if len(bucket) >= per_query_cap:
                break
            identifier = str(doc.get("identifier") or "").strip()
            if not identifier or identifier in seen_identifiers:
                continue
            seen_identifiers.add(identifier)

            raw_title = _strip_html(_flatten_meta_str(doc.get("title"))) or identifier
            raw_desc = _strip_html(_flatten_meta_str(doc.get("description")))
            if WATERMARK_TEXT_RE.search(f"{raw_title} {raw_desc}"):
                continue

            try:
                meta_resp = http.get(
                    ARCHIVE_METADATA_URL.format(identifier=quote(identifier)),
                    timeout=15,
                )
                meta_resp.raise_for_status()
                meta = meta_resp.json()
            except Exception as exc:
                logger.debug("Skipping archive item %s (metadata error: %s)", identifier, exc)
                continue

            best_file = select_best_mp4_file(meta.get("files") or [])
            if not best_file:
                continue

            item_meta = meta.get("metadata") or {}
            creator = _strip_html(
                _flatten_meta_str(item_meta.get("creator") or doc.get("creator"))
            )
            filename = str(best_file["name"])
            encoded_filename = quote(filename, safe="/")

            bucket.append(
                ArchiveCandidate(
                    identifier=identifier,
                    filename=filename,
                    download_url=ARCHIVE_DOWNLOAD_URL.format(
                        identifier=quote(identifier),
                        filename=encoded_filename,
                    ),
                    source_page_url=f"https://archive.org/details/{quote(identifier)}",
                    raw_title=raw_title[:160],
                    raw_description=raw_desc[:600],
                    creator=creator[:120],
                    duration_seconds=int(best_file["_parsed_duration"]),
                    size_bytes=int(best_file["_parsed_size"]),
                    query_hint=query_hint,
                )
            )
        if bucket:
            buckets.append(bucket)

    # Interleave buckets round-robin so Quran, Hadith, Seerah, and Reminders are evenly mixed
    results: list[ArchiveCandidate] = []
    idx = 0
    while len(results) < max_candidates:
        added_any = False
        for bucket in buckets:
            if idx < len(bucket):
                results.append(bucket[idx])
                added_any = True
                if len(results) >= max_candidates:
                    break
        if not added_any:
            break
        idx += 1

    return results


def download_candidate_bytes(
    url: str,
    *,
    max_bytes: int = MAX_FILE_BYTES,
    session: requests.Session | None = None,
) -> bytes | None:
    """Streams an MP4 download into memory while enforcing a hard byte ceiling."""
    http = session or requests.Session()
    http.headers.setdefault("User-Agent", USER_AGENT)
    try:
        with http.get(url, stream=True, timeout=60) as resp:
            resp.raise_for_status()
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=128 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    return None
                chunks.append(chunk)
            if total < MIN_FILE_BYTES:
                return None
            return b"".join(chunks)
    except Exception as exc:
        logger.warning("Download failed for %s: %s", url, exc)
        return None


def probe_video_bytes(video_bytes: bytes) -> tuple[int | None, int, int]:
    """
    Probes MP4 bytes via local ffprobe.
    Returns `(duration_seconds, width, height)` or `(None, 0, 0)` on failure.
    """
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp:
            tmp.write(video_bytes)
            tmp_path = tmp.name

        probe = _run_ffprobe(tmp_path)
        if not probe:
            return None, 0, 0

        fmt = probe.get("format") or {}
        duration_raw = fmt.get("duration")
        duration = int(round(float(duration_raw))) if duration_raw else None

        width = 0
        height = 0
        for stream in probe.get("streams") or []:
            if stream.get("codec_type") == "video":
                width = int(stream.get("width") or 0)
                height = int(stream.get("height") or 0)
                if duration is None and stream.get("duration"):
                    duration = int(round(float(stream["duration"])))
                break

        return duration, width, height
    except Exception as exc:
        logger.warning("ffprobe failed on downloaded candidate: %s", exc)
        return None, 0, 0
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def screen_and_enrich_candidate(
    candidate: ArchiveCandidate,
    video_bytes: bytes,
    *,
    topics_by_slug: dict[str, str],
) -> ScreeningResult:
    """
    Uses Gemini (when configured) on a sampled keyframe + metadata to:
    1. Reject videos with visible TikTok / Instagram / Snapchat / social watermarks.
    2. Confirm it is authentic Islamic content (Quran, Hadith, Seerah, short lecture).
    3. Generate a clean title, 1–2 sentence description, speaker attribution, and topic tag.

    Falls back to deterministic metadata cleanup if Gemini is unavailable.
    """
    valid_slugs = set(topics_by_slug.keys())
    fallback_slug = infer_topic_slug(
        f"{candidate.query_hint} {candidate.raw_title} {candidate.raw_description}",
        valid_slugs,
    )
    fallback_title = re.sub(r"\.[a-z0-9]{2,4}$", "", candidate.raw_title, flags=re.I)
    fallback_title = re.sub(r"[_\-]+", " ", fallback_title).strip()[:75] or "Islamic Reflection"
    fallback_desc = f"A short verified Islamic reflection: {fallback_title}."
    fallback_speaker = candidate.creator or ""

    api_key = (getattr(settings, "GEMINI_API_KEY", "") or "").strip()
    if not api_key:
        return ScreeningResult(
            accepted=True,
            has_social_watermark=False,
            title=fallback_title,
            description=fallback_desc,
            topic_slug=fallback_slug,
            speaker=fallback_speaker,
        )

    try:
        from google import genai
        from google.genai import types

        poster_bytes = extract_video_poster_bytes(
            video_bytes,
            suffix=".mp4",
            duration_ms=candidate.duration_seconds * 1000,
        )
        topic_list = ", ".join(f"{slug} ({name})" for slug, name in topics_by_slug.items())

        prompt = (
            "You are curating short Islamic videos for Barakah (an Islamic reminders & lectures app).\n"
            "Inspect the video frame and metadata below and respond ONLY with valid JSON:\n"
            "{\n"
            '  "is_valid_islamic_clip": boolean,\n'
            '  "has_social_watermark": boolean,\n'
            '  "title": "clean concise title under 70 chars",\n'
            '  "description": "1-2 calm sentences describing what this Islamic clip is about",\n'
            '  "topic_slug": "one exact slug from the allowed list",\n'
            '  "speaker": "scholar/reciter name or clean source attribution",\n'
            '  "reason": "brief reason if rejected"\n'
            "}\n\n"
            "RULES:\n"
            "- Set has_social_watermark=true if you see ANY TikTok logo, Instagram Reels logo, "
            "Snapchat watermark, CapCut watermark, or intrusive social media handle overlay.\n"
            "- Set is_valid_islamic_clip=false if it is secular, promotional/spam, a music video, "
            "or not clearly Islamic (Quran, Hadith, Seerah, Duas, Fiqh, or beneficial Islamic lecture).\n"
            f"- Allowed topic_slug values: {topic_list}\n\n"
            f"Metadata:\n"
            f"Raw title: {candidate.raw_title}\n"
            f"Creator: {candidate.creator or 'Unknown'}\n"
            f"Raw description: {candidate.raw_description[:400]}\n"
            f"Duration: {candidate.duration_seconds}s"
        )

        contents: list = [prompt]
        if poster_bytes:
            contents.append(
                types.Part.from_bytes(data=poster_bytes, mime_type="image/jpeg")
            )

        client = genai.Client(api_key=api_key)
        model_name = (
            getattr(settings, "GEMINI_MODEL_PRIMARY", "")
            or getattr(settings, "GEMINI_PRIMARY_MODEL", "")
            or "gemini-2.5-flash-lite"
        ).strip()
        response = client.models.generate_content(
            model=model_name,
            contents=contents,
            config=types.GenerateContentConfig(
                temperature=0.2,
                response_mime_type="application/json",
            ),
        )
        raw_json = (getattr(response, "text", "") or "").strip()
        data = json.loads(raw_json)

        has_watermark = bool(data.get("has_social_watermark", False))
        is_valid = bool(data.get("is_valid_islamic_clip", False))
        chosen_slug = str(data.get("topic_slug") or "").strip().lower()
        if chosen_slug not in valid_slugs:
            chosen_slug = fallback_slug

        clean_title = str(data.get("title") or fallback_title).strip()[:75] or fallback_title
        clean_desc = str(data.get("description") or fallback_desc).strip()[:400] or fallback_desc
        clean_speaker = str(data.get("speaker") or fallback_speaker).strip()[:100] or fallback_speaker

        return ScreeningResult(
            accepted=(is_valid and not has_watermark),
            has_social_watermark=has_watermark,
            title=clean_title,
            description=clean_desc,
            topic_slug=chosen_slug,
            speaker=clean_speaker,
            reason=str(data.get("reason") or ""),
        )
    except Exception as exc:
        logger.warning(
            "Gemini pre-screening failed for %s (%s); falling back to metadata",
            candidate.identifier,
            exc,
        )
        return ScreeningResult(
            accepted=True,
            has_social_watermark=False,
            title=fallback_title,
            description=fallback_desc,
            topic_slug=fallback_slug,
            speaker=fallback_speaker,
        )


def get_or_create_curated_creator(
    username: str = "barakah_archive",
    *,
    email: str = "",
) -> User:
    """
    Resolves the creator account for ingested clips.
    If `email` is provided and matches an existing user, uses that account directly
    so an admin can review/clean up ingested clips from their Profile.
    """
    clean_email = (email or "").strip()
    if clean_email:
        existing_by_email = User.objects.filter(email__iexact=clean_email).first()
        if existing_by_email is not None:
            return existing_by_email

    clean_username = username.strip().lower()
    user, created = User.objects.get_or_create(
        username=clean_username,
        defaults={
            "email": clean_email or f"{clean_username}@barakah.app",
            "full_name": "Barakah Archive",
            "bio": "Curated public-domain and open-license Islamic reminders, Quran recitations, and short lectures.",
            "role": User.Role.SCHOLAR,
            "is_email_verified": True,
            "is_verified_creator": True,
            "onboarding_completed": True,
            "badge_title": "Curated Archive",
        },
    )
    if created:
        user.set_unusable_password()
        user.save(update_fields=["password"])
    return user


def ingest_single_candidate(
    candidate: ArchiveCandidate,
    *,
    creator: User,
    topics_by_slug: dict[str, str],
    discard_rejected: bool = True,
    session: requests.Session | None = None,
) -> tuple[str, str]:
    """
    Downloads, probes, screens, submits to quarantine, and runs `verify_submission`
    for a single Internet Archive candidate.

    Returns `(status, detail)` where `status` is one of:
    `"approved"`, `"skipped_download"`, `"skipped_duplicate"`, `"skipped_duration"`,
    `"skipped_watermark"`, `"skipped_moderation"`.
    """
    video_bytes = download_candidate_bytes(candidate.download_url, session=session)
    if not video_bytes:
        return "skipped_download", f"Could not download {candidate.identifier}"

    sha256 = compute_sha256(video_bytes)
    if UploadedMedia.objects.filter(sha256=sha256).exists():
        return "skipped_duplicate", f"Already uploaded ({candidate.identifier})"
    if FingerprintDecision.objects.filter(
        sha256=sha256, decision=FingerprintDecision.Decision.REJECTED
    ).exists():
        return "skipped_duplicate", f"Previously rejected hash ({candidate.identifier})"

    probed_dur, width, height = probe_video_bytes(video_bytes)
    actual_dur = probed_dur or candidate.duration_seconds
    if actual_dur < MIN_DURATION_SECONDS or actual_dur > MAX_DURATION_SECONDS:
        return "skipped_duration", f"Duration {actual_dur}s outside 15–180s ({candidate.identifier})"
    if width and height and (width < 320 or height < 240):
        return "skipped_duration", f"Resolution too low {width}x{height} ({candidate.identifier})"

    screening = screen_and_enrich_candidate(
        candidate, video_bytes, topics_by_slug=topics_by_slug
    )
    if not screening.accepted:
        reason = (
            "social watermark detected"
            if screening.has_social_watermark
            else (screening.reason or "not suitable Islamic short clip")
        )
        return "skipped_watermark", f"Screened out {candidate.identifier}: {reason}"

    topic_label = topics_by_slug.get(screening.topic_slug, "Tazkiyah (Soul)")
    aspect_ratio = "9:16" if (height >= width and height > 0) else "16:9"
    caption_text = screening.description.strip()

    with transaction.atomic():
        saved_key = save_to_quarantine(
            creator.id, ContentFile(video_bytes, name="clip.mp4"), ".mp4"
        )
        upload = UploadedMedia.objects.create(
            owner=creator,
            storage_key=saved_key,
            media_type=UploadedMedia.MediaType.VIDEO,
            mime="video/mp4",
            size_bytes=len(video_bytes),
            sha256=sha256,
            status=UploadedMedia.Status.UPLOADED,
        )
        clip = Clip.objects.create(
            creator=creator,
            format=Clip.FormatChoices.REEL,
            aspect_ratio=aspect_ratio,
            title=screening.title[:75],
            caption=caption_text,
            duration_seconds=actual_dur,
            filter_key=screening.topic_slug,
            category_label=topic_label,
            topic_tags=[topic_label],
            scholar_name=screening.speaker[:100],
            verification_status=Clip.VerificationStatus.PENDING,
        )
        ClipUploadAttachment.objects.create(clip=clip, media=upload, order_index=0)
        upload.status = UploadedMedia.Status.ATTACHED
        upload.save(update_fields=["status", "updated_at"])

    # Run Barakah's exact standard AI moderation & publishing pipeline
    verify_submission(str(clip.id))
    clip.refresh_from_db()

    if clip.verification_status == Clip.VerificationStatus.APPROVED:
        return (
            "approved",
            f"Published '{clip.title}' [{topic_label}, {clip.duration_seconds}s] (id={clip.id})",
        )

    status_label = clip.verification_status
    reason_label = clip.rejection_code or clip.rejection_reason or status_label
    if discard_rejected:
        purge_quarantined_media([upload], reason="archive ingestion not approved")
        clip.delete()
    return (
        "skipped_moderation",
        f"Moderation returned {status_label} ({reason_label}) for {candidate.identifier}",
    )
