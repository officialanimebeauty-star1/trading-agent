"""Chart review stub interface (Phase 7).

Accepts image bytes and a chart-review provider protocol; returns a structured
:class:`ChartReview` with explicit disclaimers (educational analysis, not a
signal, no order placed). Non-image bytes, unsupported or oversized uploads are
refused before the provider is called, and a provider refusal is surfaced as a
refusal result, never as an analysis.

The service is read-only: it imports nothing from the execution layer or OMS.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

MAX_IMAGE_BYTES = 5 * 1024 * 1024
MIN_IMAGE_BYTES = 16
ALLOWED_MEDIA_TYPES = ("image/png", "image/jpeg", "image/webp")

SYSTEM_PROMPT = (
    "You are a trading teacher reviewing an uploaded chart image. Describe only what "
    "is visible: structure, levels and possible scenarios with explicit uncertainty. "
    "Never present the review as a signal or advice, and never claim certainty about "
    "future prices."
)

DISCLAIMERS = (
    "Educational review of an uploaded image, not a trading signal or financial advice.",
    "Chart reading is uncertain; any levels or scenarios described may be wrong.",
    "No order is placed, changed or suggested by this service.",
)


class ChartReviewError(ValueError):
    """Invalid chart review input."""


@dataclass(frozen=True)
class ChartReviewRequest:
    """Everything sent to the chart-review provider."""

    image: bytes
    media_type: str
    prompt: str
    system_prompt: str = SYSTEM_PROMPT
    symbol: str | None = None
    timeframe: str | None = None
    question: str | None = None


@runtime_checkable
class ChartReviewProvider(Protocol):
    """Provider that can look at an image and return text (or raise)."""

    def review_chart(self, request: ChartReviewRequest) -> str: ...


class ChartReviewRefused(Exception):
    """Raised by a provider when it refuses to review the image."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class FakeChartReviewProvider:
    """Deterministic provider for tests; records every request it receives."""

    reply: str = "Structure description from the fake provider."
    refusal: str | None = None
    requests: list[ChartReviewRequest] = field(default_factory=list)

    def review_chart(self, request: ChartReviewRequest) -> str:
        self.requests.append(request)
        if self.refusal is not None:
            raise ChartReviewRefused(self.refusal)
        return self.reply


@dataclass(frozen=True)
class ChartReview:
    """Outcome of one chart review request."""

    ok: bool
    text: str | None
    refusal_reason: str | None
    detail: str | None
    media_type: str | None
    image_bytes: int
    provider_called: bool
    disclaimers: tuple[str, ...] = DISCLAIMERS
    prompt: str | None = None

    @property
    def disclaimer(self) -> str:
        return " ".join(self.disclaimers)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "text": self.text,
            "refusal_reason": self.refusal_reason,
            "detail": self.detail,
            "media_type": self.media_type,
            "image_bytes": self.image_bytes,
            "provider_called": self.provider_called,
            "disclaimers": list(self.disclaimers),
            "prompt": self.prompt,
        }


def detect_image_type(data: bytes) -> str | None:
    """Sniff PNG / JPEG / WEBP from magic bytes; None when it is not one."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < MIN_IMAGE_BYTES:
        return None
    raw = bytes(data)
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _normalize_media_type(media_type: str) -> str:
    text = str(media_type).strip().lower()
    if text == "image/jpg":
        return "image/jpeg"
    return text


def build_chart_prompt(
    *,
    symbol: str | None = None,
    timeframe: str | None = None,
    question: str | None = None,
) -> str:
    parts = ["Review this chart image."]
    if symbol:
        parts.append(f"Symbol label provided by the user: {symbol}.")
    if timeframe:
        parts.append(f"Timeframe label provided by the user: {timeframe}.")
    if question:
        parts.append(f"Question: {question}")
    parts.append(
        "Describe structure, visible levels and scenarios with explicit uncertainty. "
        "State that this is educational and not a signal."
    )
    return " ".join(parts)


def _refuse(
    reason: str,
    *,
    detail: str | None,
    media_type: str | None,
    image_bytes: int,
    provider_called: bool = False,
    prompt: str | None = None,
) -> ChartReview:
    return ChartReview(
        ok=False,
        text=None,
        refusal_reason=reason,
        detail=detail,
        media_type=media_type,
        image_bytes=image_bytes,
        provider_called=provider_called,
        prompt=prompt,
    )


def review_chart(
    image: bytes,
    *,
    provider: ChartReviewProvider,
    media_type: str | None = None,
    symbol: str | None = None,
    timeframe: str | None = None,
    question: str | None = None,
) -> ChartReview:
    """Validate image bytes and hand them to the provider with a disclaimer.

    Refuses (without calling the provider) empty bytes, oversized uploads,
    non-image bytes and declared unsupported media types. A provider refusal
    (:class:`ChartReviewRefused`) or a ``"REFUSED: ..."`` response becomes a
    refusal result with no analysis text.
    """
    if not isinstance(image, (bytes, bytearray)) or len(image) == 0:
        return _refuse(
            "empty_image",
            detail="no image bytes were provided",
            media_type=media_type,
            image_bytes=0,
        )
    size = len(image)
    if size > MAX_IMAGE_BYTES:
        return _refuse(
            "image_too_large",
            detail=f"image is {size} bytes, maximum is {MAX_IMAGE_BYTES}",
            media_type=media_type,
            image_bytes=size,
        )
    if media_type is not None:
        declared = _normalize_media_type(media_type)
        if declared not in ALLOWED_MEDIA_TYPES:
            return _refuse(
                "unsupported_media_type",
                detail=f"media type {media_type!r} is not one of {list(ALLOWED_MEDIA_TYPES)}",
                media_type=declared,
                image_bytes=size,
            )
    detected = detect_image_type(bytes(image))
    if detected is None:
        return _refuse(
            "not_an_image",
            detail=(
                f"uploaded {size} bytes are not a PNG, JPEG or WEBP image; "
                "chart review needs an image of a chart"
            ),
            media_type=media_type,
            image_bytes=size,
        )
    if media_type is not None and _normalize_media_type(media_type) != detected:
        return _refuse(
            "media_type_mismatch",
            detail=f"declared {media_type!r} but the bytes are {detected}",
            media_type=detected,
            image_bytes=size,
        )

    prompt = build_chart_prompt(symbol=symbol, timeframe=timeframe, question=question)
    request = ChartReviewRequest(
        image=bytes(image),
        media_type=detected,
        prompt=prompt,
        symbol=symbol,
        timeframe=timeframe,
        question=question,
    )
    try:
        response_text = provider.review_chart(request)
    except ChartReviewRefused as exc:
        return _refuse(
            "provider_refused",
            detail=str(exc.reason),
            media_type=detected,
            image_bytes=size,
            provider_called=True,
            prompt=prompt,
        )
    except Exception as exc:  # noqa: BLE001 - provider errors become a plain refusal result
        return _refuse(
            "provider_error",
            detail=str(exc),
            media_type=detected,
            image_bytes=size,
            provider_called=True,
            prompt=prompt,
        )
    text = (response_text or "").strip()
    if not text:
        return _refuse(
            "empty_response",
            detail="provider returned no text",
            media_type=detected,
            image_bytes=size,
            provider_called=True,
            prompt=prompt,
        )
    if text.lower().startswith("refused:"):
        return _refuse(
            "provider_refused",
            detail=text.split(":", 1)[1].strip() or "provider refused the image",
            media_type=detected,
            image_bytes=size,
            provider_called=True,
            prompt=prompt,
        )
    return ChartReview(
        ok=True,
        text=text,
        refusal_reason=None,
        detail=None,
        media_type=detected,
        image_bytes=size,
        provider_called=True,
        prompt=prompt,
    )


__all__ = [
    "ALLOWED_MEDIA_TYPES",
    "ChartReview",
    "ChartReviewError",
    "ChartReviewProvider",
    "ChartReviewRefused",
    "ChartReviewRequest",
    "DISCLAIMERS",
    "FakeChartReviewProvider",
    "MAX_IMAGE_BYTES",
    "SYSTEM_PROMPT",
    "build_chart_prompt",
    "detect_image_type",
    "review_chart",
]
