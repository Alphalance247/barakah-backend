"""
Pure, deterministic moderation decision engine (§7.6).
Zero database or network I/O so every single threshold and trust-level rule is
directly covered by fast unit tests.

NOTE (R-1): A `Decision(outcome="REJECT")` is strictly a PROPOSAL — the pipeline
calls `propose_rejection()` (never `reject()`), so a human reviewer always confirms.
"""
from dataclasses import dataclass
from typing import Literal
from pydantic import BaseModel, Field


class AiVerdict(BaseModel):
    """Structured JSON output validated from Gemini (§7.5)."""

    nud: int = Field(ge=0, le=3)
    gor: int = Field(ge=0, le=3)
    imm: int = Field(ge=0, le=3)
    mus: int = Field(ge=0, le=3)
    prf: int = Field(ge=0, le=3)
    hat: int = Field(ge=0, le=3)
    mck: int = Field(ge=0, le=3)
    ext: int = Field(ge=0, le=3)
    tkf: int = Field(ge=0, le=3)
    hrm: int = Field(ge=0, le=3)
    spm: int = Field(ge=0, le=3)
    rel: int = Field(ge=0, le=2)
    cf: int = Field(ge=0, le=2)
    # Optional location hints (R-3) when a category >= 2
    fi: int | None = Field(default=None, ge=0, le=60)
    src: Literal["v", "a", "t"] | None = None


@dataclass
class PriorStageResults:
    """Results from non-AI stages S1–S6 passed into the decision engine."""

    rejected_code: str | None = None
    rejected_part: Literal["VISUALS", "AUDIO", "CAPTION", "IMAGE", "FILE"] | None = None
    strike_recommended: bool = False
    is_duplicate_confirmed: bool = False
    frame_timestamps_ms: list[int] | None = None
    is_image_post: bool = False


@dataclass
class Decision:
    outcome: Literal["APPROVE", "REJECT", "UNCERTAIN", "HUMAN_REVIEW"]
    reason_code: str | None = None
    strike_recommended: bool = False
    part: Literal["VISUALS", "AUDIO", "CAPTION", "IMAGE", "FILE"] | None = None
    media_index: int | None = None
    at_ms: int | None = None


HARD_FIELDS: tuple[tuple[str, str], ...] = (
    ("nud", "NUDITY"),
    ("gor", "GORE"),
    ("ext", "EXTREMISM"),
    ("mck", "MOCKERY"),
)

POLICY_FIELDS: tuple[tuple[str, str], ...] = (
    ("hat", "HATE"),
    ("tkf", "TAKFIR"),
    ("imm", "IMMODEST"),
    ("mus", "MUSIC"),
    ("prf", "PROFANITY"),
    ("hrm", "HARAM_PROMO"),
    ("spm", "SPAM"),
)

ALL_CATEGORY_FIELDS = HARD_FIELDS + POLICY_FIELDS


def _resolve_location(
    verdict: AiVerdict,
    code: str,
    prior: PriorStageResults,
) -> tuple[Literal["VISUALS", "AUDIO", "CAPTION", "IMAGE", "FILE"], int | None, int | None]:
    """Maps AI `src` and `fi` frame index into R-3 (part, media_index, at_ms)."""
    media_index: int | None = None
    at_ms: int | None = None

    if verdict.src == "a" or code == "MUSIC":
        part: Literal["VISUALS", "AUDIO", "CAPTION", "IMAGE", "FILE"] = "AUDIO"
    elif verdict.src == "t" or code in ("SPAM",):
        part = "CAPTION"
    elif prior.is_image_post:
        part = "IMAGE"
    else:
        part = "VISUALS"

    if verdict.fi is not None:
        if prior.is_image_post:
            media_index = verdict.fi
        elif prior.frame_timestamps_ms and 0 <= verdict.fi < len(prior.frame_timestamps_ms):
            at_ms = prior.frame_timestamps_ms[verdict.fi]

    return part, media_index, at_ms


def decide(
    verdict: AiVerdict | None,
    prior: PriorStageResults,
    trust_level: str = "NEW",
    *,
    ai_blocked: bool = False,
) -> Decision:
    """
    Evaluates non-AI stage outcomes + AI verdict + uploader trust level according to §7.6.
    Always fails closed: missing/invalid/blocked AI responses go to HUMAN_REVIEW.
    """
    # Rule 1: Any earlier non-AI stage (S2–S4) proposed a rejection
    if prior.rejected_code:
        return Decision(
            outcome="REJECT",
            reason_code=prior.rejected_code,
            strike_recommended=prior.strike_recommended,
            part=prior.rejected_part or ("IMAGE" if prior.is_image_post else "CAPTION"),
        )

    # Safety filter block or missing/unparseable AI response -> fail closed to HUMAN_REVIEW
    if ai_blocked or verdict is None:
        return Decision(outcome="HUMAN_REVIEW")

    # Rule 2: Hard violations (nud, gor, ext, mck >= 2) -> REJECT + strike recommended
    for field_name, code in HARD_FIELDS:
        if getattr(verdict, field_name) >= 2:
            part, media_idx, at_ms = _resolve_location(verdict, code, prior)
            return Decision(
                outcome="REJECT",
                reason_code=code,
                strike_recommended=True,
                part=part,
                media_index=media_idx,
                at_ms=at_ms,
            )

    # Rule 3: Policy violations >= 2 with high confidence (cf == 2) -> REJECT
    for field_name, code in POLICY_FIELDS:
        if field_name == "mus":
            continue  # Never proposes a rejection on its own; see Rule 4b
        if getattr(verdict, field_name) >= 2:
            if verdict.cf == 2:
                part, media_idx, at_ms = _resolve_location(verdict, code, prior)
                return Decision(
                    outcome="REJECT",
                    reason_code=code,
                    strike_recommended=False,
                    part=part,
                    media_index=media_idx,
                    at_ms=at_ms,
                )
            return Decision(outcome="UNCERTAIN")

    # Rule 4: Clearly not Islamic (rel == 0) with high confidence (cf == 2) -> REJECT NOT_ISLAMIC
    if verdict.rel == 0:
        if verdict.cf == 2:
            part, media_idx, at_ms = _resolve_location(verdict, "NOT_ISLAMIC", prior)
            return Decision(
                outcome="REJECT",
                reason_code="NOT_ISLAMIC",
                strike_recommended=False,
                part=part,
                media_index=media_idx,
                at_ms=at_ms,
            )
        return Decision(outcome="UNCERTAIN")

    # Rule 4b: Music >= 2 -> HUMAN_REVIEW, at any confidence. The model can mistake background
    # humming or ambience under beneficial speech for music, so a person decides.
    if verdict.mus >= 2:
        return Decision(outcome="HUMAN_REVIEW", reason_code="MUSIC")

    # Rule 5: Any borderline score (== 1), unclear Islamic relevance (rel == 1), or low confidence (cf == 0)
    if verdict.rel == 1 or verdict.cf == 0:
        return Decision(outcome="UNCERTAIN")

    for field_name, _code in ALL_CATEGORY_FIELDS:
        if getattr(verdict, field_name) == 1:
            return Decision(outcome="UNCERTAIN")

    # Rule 6: All categories 0, rel == 2, cf >= 1
    # Trust level adjustments (§7.6)
    normalized_trust = (trust_level or "NEW").upper()
    if normalized_trust in ("RESTRICTED", "SUSPENDED"):
        return Decision(outcome="HUMAN_REVIEW")

    if normalized_trust == "NEW" and verdict.cf < 2:
        return Decision(outcome="UNCERTAIN")

    return Decision(outcome="APPROVE")
