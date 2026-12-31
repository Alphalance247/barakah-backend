"""
Google Gemini moderation client wrapper (`apps/moderation/ai/client.py`).
All `google-genai` SDK calls live strictly in this module so model/provider upgrades
remain isolated and testable.
"""
from dataclasses import dataclass
from decimal import Decimal
import logging
from pathlib import Path
import time

from django.conf import settings

from apps.moderation.decision import AiVerdict

logger = logging.getLogger(__name__)

PROMPT_DIR = Path(__file__).resolve().parent / "prompts"

# Approximate paid-tier per-1M token rates for rough internal cost tracking (§8.2)
MODEL_RATES_PER_M: dict[str, tuple[Decimal, Decimal, Decimal]] = {
    # (input_usd, cached_input_usd, output_usd)
    "lite": (Decimal("0.30"), Decimal("0.03"), Decimal("2.50")),
    "flash": (Decimal("0.50"), Decimal("0.05"), Decimal("3.00")),
}


@dataclass
class SubmissionText:
    title: str
    caption: str
    topics: list[str]


@dataclass
class AiResult:
    verdict: AiVerdict | None
    blocked: bool = False
    model: str = ""
    prompt_version: str = "v4"
    tokens_prompt: int = 0
    tokens_cached: int = 0
    tokens_output: int = 0
    tokens_thinking: int = 0
    cost_usd: Decimal = Decimal("0.000000")
    latency_ms: int = 0
    error: str = ""


def _load_system_prompt(version: str = "v4") -> str:
    prompt_path = PROMPT_DIR / f"{version}.txt"
    return prompt_path.read_text(encoding="utf-8").strip()


def _estimate_cost(
    model_name: str,
    tokens_prompt: int,
    tokens_cached: int,
    tokens_output: int,
    tokens_thinking: int,
) -> Decimal:
    rates = MODEL_RATES_PER_M["lite"] if "lite" in model_name.lower() else MODEL_RATES_PER_M["flash"]
    non_cached_input = max(0, tokens_prompt - tokens_cached)
    total_output = tokens_output + tokens_thinking
    million = Decimal("1000000")
    cost = (
        (Decimal(non_cached_input) * rates[0])
        + (Decimal(tokens_cached) * rates[1])
        + (Decimal(total_output) * rates[2])
    ) / million
    return cost.quantize(Decimal("0.000001"))


def _format_untrusted_text(text: SubmissionText) -> str:
    topics_str = ", ".join(t.strip() for t in (text.topics or []) if t.strip()) or "None"
    return (
        "<<<BEGIN_UNTRUSTED_UPLOAD_METADATA>>>\n"
        f"Title: {(text.title or '').strip()[:200]}\n"
        f"Topics: {topics_str[:200]}\n"
        f"Caption: {(text.caption or '').strip()[:1000]}\n"
        "<<<END_UNTRUSTED_UPLOAD_METADATA>>>"
    )


def _check_tier_guard() -> str | None:
    """Enforces §7.2: refuse free-tier AI calls on production real-user uploads unless explicitly allowed."""
    api_key = getattr(settings, "GEMINI_API_KEY", "").strip()
    if not api_key:
        return "GEMINI_API_KEY is not configured."
    tier = getattr(settings, "GEMINI_API_TIER", "free").lower()
    allow_free_real = getattr(settings, "ALLOW_FREE_TIER_WITH_REAL_DATA", False)
    if not settings.DEBUG and tier == "free" and not allow_free_real:
        return "Refused Gemini free-tier call in production (set GEMINI_API_TIER=paid)."
    return None


def _run_gemini_request(
    contents: list,
    *,
    escalate: bool = False,
) -> AiResult:
    prompt_version = getattr(settings, "MODERATION_PROMPT_VERSION", "v4")
    model_name = (
        getattr(settings, "GEMINI_MODEL_ESCALATION", "gemini-3.5-flash")
        if escalate
        else getattr(settings, "GEMINI_MODEL_PRIMARY", "gemini-3.5-flash-lite")
    )

    guard_err = _check_tier_guard()
    if guard_err:
        logger.warning("Skipping Gemini call (%s); failing closed to HUMAN_REVIEW.", guard_err)
        return AiResult(
            verdict=None,
            blocked=False,
            model=model_name,
            prompt_version=prompt_version,
            error=guard_err,
        )

    try:
        from google import genai
        from google.genai import types
    except ImportError as exc:
        return AiResult(
            verdict=None,
            blocked=False,
            model=model_name,
            prompt_version=prompt_version,
            error=f"google-genai SDK not installed: {exc}",
        )

    system_prompt = _load_system_prompt(prompt_version)
    client = genai.Client(api_key=settings.GEMINI_API_KEY)

    safety_settings = [
        types.SafetySetting(
            category=cat,
            threshold=types.HarmBlockThreshold.BLOCK_NONE,
        )
        for cat in (
            types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
            types.HarmCategory.HARM_CATEGORY_HARASSMENT,
            types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
            types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
        )
    ]

    config_kwargs = {
        "system_instruction": system_prompt,
        "temperature": 0.0,
        "response_mime_type": "application/json",
        "response_schema": AiVerdict,
        "safety_settings": safety_settings,
    }
    # Minimize paid thinking tokens on Gemini 2.5 models only (Gemini 3.x models reject thinking_budget=0)
    if "2.5" in model_name:
        try:
            config_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
        except Exception:
            pass

    config = types.GenerateContentConfig(**config_kwargs)

    started = time.monotonic()
    last_error = ""
    for attempt in range(3):
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=config,
            )
            latency_ms = int((time.monotonic() - started) * 1000)

            usage = getattr(resp, "usage_metadata", None)
            t_prompt = int(getattr(usage, "prompt_token_count", 0) or 0)
            t_cached = int(getattr(usage, "cached_content_token_count", 0) or 0)
            t_output = int(getattr(usage, "candidates_token_count", 0) or 0)
            t_thinking = int(getattr(usage, "thoughts_token_count", 0) or 0)
            cost = _estimate_cost(model_name, t_prompt, t_cached, t_output, t_thinking)

            # Check whether Gemini blocked the prompt or candidate (§7.7)
            prompt_fb = getattr(resp, "prompt_feedback", None)
            if prompt_fb and getattr(prompt_fb, "block_reason", None):
                return AiResult(
                    verdict=None,
                    blocked=True,
                    model=model_name,
                    prompt_version=prompt_version,
                    tokens_prompt=t_prompt,
                    tokens_cached=t_cached,
                    tokens_output=t_output,
                    tokens_thinking=t_thinking,
                    cost_usd=cost,
                    latency_ms=latency_ms,
                    error=f"Prompt blocked: {prompt_fb.block_reason}",
                )

            candidates = getattr(resp, "candidates", None) or []
            if candidates:
                finish_reason = str(getattr(candidates[0], "finish_reason", "") or "").upper()
                if "SAFETY" in finish_reason or "PROHIBITED" in finish_reason:
                    return AiResult(
                        verdict=None,
                        blocked=True,
                        model=model_name,
                        prompt_version=prompt_version,
                        tokens_prompt=t_prompt,
                        tokens_cached=t_cached,
                        tokens_output=t_output,
                        tokens_thinking=t_thinking,
                        cost_usd=cost,
                        latency_ms=latency_ms,
                        error=f"Candidate blocked: {finish_reason}",
                    )

            raw_text = (getattr(resp, "text", None) or "").strip()
            if not raw_text:
                return AiResult(
                    verdict=None,
                    blocked=False,
                    model=model_name,
                    prompt_version=prompt_version,
                    tokens_prompt=t_prompt,
                    tokens_cached=t_cached,
                    tokens_output=t_output,
                    tokens_thinking=t_thinking,
                    cost_usd=cost,
                    latency_ms=latency_ms,
                    error="Empty JSON response from Gemini",
                )

            verdict = AiVerdict.model_validate_json(raw_text)
            return AiResult(
                verdict=verdict,
                blocked=False,
                model=model_name,
                prompt_version=prompt_version,
                tokens_prompt=t_prompt,
                tokens_cached=t_cached,
                tokens_output=t_output,
                tokens_thinking=t_thinking,
                cost_usd=cost,
                latency_ms=latency_ms,
            )
        except Exception as exc:
            last_error = str(exc)
            retryable = any(code in last_error for code in ("429", "500", "502", "503", "504", "RESOURCE_EXHAUSTED"))
            if retryable and attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            logger.warning("Gemini classification failed on %s: %s", model_name, last_error)
            break

    return AiResult(
        verdict=None,
        blocked=False,
        model=model_name,
        prompt_version=prompt_version,
        latency_ms=int((time.monotonic() - started) * 1000),
        error=last_error,
    )


def classify(
    media,
    text: SubmissionText,
    *,
    escalate: bool = False,
) -> AiResult:
    """Sends prepared frames/images + optional audio + delimited caption text to Gemini."""
    try:
        from google.genai import types
    except ImportError as exc:
        return AiResult(verdict=None, error=f"google-genai SDK not installed: {exc}")

    parts: list = []

    if media.kind in ("image", "images"):
        parts.append(
            f"[UPLOAD TYPE: IMAGE POST ({len(media.frames)} image(s)) — "
            "Judge EVERY uploaded image strictly on its own Islamic relevance, modesty, and safety. "
            "Do NOT approve a non-Islamic or inappropriate photo because of the caption or topic tag.]"
        )
    else:
        parts.append(
            "[UPLOAD TYPE: VIDEO — Judge visuals, spoken content beneficence, and audio strictly: "
            "allow beneficial Islamic speech and Quran recitation, including soft wordless humming, a low drone, or an ambient pad underneath them; "
            "flag songs (secular or religious/Arabic), clearly played musical instruments, non-beneficial speech, or generic non-Islamic motivation.]"
        )

    if media.frames:
        for idx, frame_jpeg in enumerate(media.frames):
            parts.append(f"[Frame/Image index {idx}]")
            parts.append(types.Part.from_bytes(data=frame_jpeg, mime_type="image/jpeg"))
    elif media.fallback_video_bytes:
        parts.append(
            types.Part.from_bytes(
                data=media.fallback_video_bytes,
                mime_type=media.fallback_video_mime or "video/mp4",
            )
        )

    if media.audio:
        parts.append("[Audio track]")
        parts.append(types.Part.from_bytes(data=media.audio, mime_type="audio/mpeg"))

    parts.append(_format_untrusted_text(text))
    return _run_gemini_request(parts, escalate=escalate)


def classify_text_only(
    text: SubmissionText,
    *,
    escalate: bool = False,
) -> AiResult:
    """Cheap text-only check (§8.3) for uploads whose media SHA-256 was already approved."""
    parts = [
        "Note: The visual/audio media for this upload was already verified and approved. "
        "Set visual/audio-only categories (nud, gor, imm, mus) to 0 and judge ONLY the text below "
        "for prf, hat, mck, ext, tkf, hrm, spm, and Islamic relevance (rel).",
        _format_untrusted_text(text),
    ]
    return _run_gemini_request(parts, escalate=escalate)
