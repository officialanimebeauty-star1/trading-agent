"""LLM provider protocol for the teacher service (Phase 7).

No network here: the teacher only talks to an injected client implementing
:class:`LLMClient`. :class:`FakeLLMClient` is a deterministic stand-in used by
tests and by the sample harness; the prompt and the request are recorded so
tests can inspect exactly what was sent.

The teacher is read-only: nothing in this package imports the execution layer
or the OMS, and the provider returns text only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Protocol, Sequence, runtime_checkable

DEFAULT_SYSTEM_PROMPT = (
    "You are a trading teacher. Explain the stored record in plain language, using "
    "only the facts provided. Do not invent, estimate or compute new numbers. "
    "This is education, not a signal, advice, or a promise of future results."
)


@dataclass(frozen=True)
class LLMRequest:
    """One completion request: system instruction + user prompt."""

    system: str
    prompt: str
    max_tokens: int | None = None


@dataclass(frozen=True)
class LLMResponse:
    """One completion response."""

    text: str
    model: str | None = None


@runtime_checkable
class LLMClient(Protocol):
    """The minimal interface the teacher needs from any language model."""

    def complete(self, request: LLMRequest) -> LLMResponse: ...


@dataclass
class FakeLLMClient:
    """Deterministic in-process client for tests.

    ``replies`` may hold strings or callables taking the request; once they are
    used up ``default_reply`` is returned. Every request is appended to
    ``requests``.
    """

    replies: Sequence[str | Callable[[LLMRequest], str]] = ()
    default_reply: str = "Explanation unavailable in fake client."
    model: str = "fake-llm"

    def __post_init__(self) -> None:
        self.requests: list[LLMRequest] = []

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        index = len(self.requests) - 1
        if index < len(self.replies):
            reply = self.replies[index]
            text = reply(request) if callable(reply) else str(reply)
        else:
            text = self.default_reply
        return LLMResponse(text=text, model=self.model)


__all__ = [
    "DEFAULT_SYSTEM_PROMPT",
    "FakeLLMClient",
    "LLMClient",
    "LLMRequest",
    "LLMResponse",
]
