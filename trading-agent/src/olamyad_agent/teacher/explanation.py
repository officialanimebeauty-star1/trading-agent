"""Signal and rejection explanations built strictly from stored records (Phase 7).

The rules:

- the fact sheet is templated from stored fields only (prices, stop, targets,
  RR, rationale conditions/values, confidence status, regime);
- the prompt sent to the language model contains only those stored fields;
- the model narrative is sanitised against the set of numbers present in the
  stored facts: any number the model adds is replaced with
  ``[unverified number]`` and recorded as a warning;
- when no language model is supplied the explanation is the templated fact
  sheet alone;
- explanations carry a disclaimer: education, not a signal or advice.

Nothing here imports the execution layer or the OMS; the teacher only reads
records and returns text.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

from .facts import (
    collect_stored_numbers,
    fmt_any,
    format_number,
    plain_value,
    sanitize_narrative,
)
from .provider import DEFAULT_SYSTEM_PROMPT, LLMClient, LLMRequest

DISCLAIMER = (
    "Educational explanation of a stored record, not investment advice or a "
    "trading signal. Past performance does not guarantee future results."
)

SIGNAL_FIELDS = (
    "id",
    "symbol",
    "timeframe",
    "direction",
    "status",
    "entry_zone_low",
    "entry_zone_high",
    "entry_price",
    "stop_loss",
    "tp1",
    "tp2",
    "tp3",
    "rr",
    "confidence",
    "confidence_sample_size",
    "invalidation",
    "expires_at",
    "created_at",
    "strategy_version",
)

REJECTION_FIELDS = (
    "status",
    "reason",
    "reasons",
    "codes",
    "rejection_codes",
    "primary_code",
    "message",
    "detail",
    "details",
    "setup_found",
    "symbol",
    "timeframe",
    "strategy_id",
    "strategy_version",
    "direction",
    "side",
    "index",
    "time",
    "decision_time",
    "rr",
    "entry_price",
    "stop_loss",
    "take_profit",
    "signal_id",
)


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _is_signal_like(obj: Any) -> bool:
    if isinstance(obj, Mapping):
        return any(k in obj for k in ("symbol", "direction", "stop_loss", "rationale"))
    return hasattr(obj, "symbol") or hasattr(obj, "rationale")


def signal_facts(signal: Any) -> dict[str, Any]:
    """Whitelisted plain-JSON facts from a stored signal row or mapping."""
    if not _is_signal_like(signal):
        raise ValueError("signal must be a stored signal row or mapping with stored fields")
    rationale_raw = _field(signal, "rationale")
    rationale = plain_value(rationale_raw) if isinstance(rationale_raw, Mapping) else {}
    if not isinstance(rationale, dict):
        rationale = {}
    facts: dict[str, Any] = {}
    for name in SIGNAL_FIELDS:
        value = plain_value(_field(signal, name))
        if value is not None:
            facts[name] = value
    if "rr" not in facts and rationale.get("rr") is not None:
        facts["rr"] = plain_value(rationale.get("rr"))
    facts["strategy_name"] = rationale.get("strategy_id") or plain_value(
        _field(signal, "strategy_name")
    )
    facts["rationale"] = rationale
    return facts


def _rationale_lines(rationale: Mapping[str, Any]) -> list[str]:
    lines: list[str] = []
    if not rationale:
        lines.append("No structured rationale was recorded for this signal.")
        return lines
    if rationale.get("regime") not in (None, ""):
        lines.append(f"Market regime at decision: {fmt_any(rationale.get('regime'))}")
    conditions = rationale.get("conditions")
    if isinstance(conditions, Mapping) and conditions:
        lines.append("Recorded entry conditions:")
        for key in sorted(conditions):
            lines.append(f"- condition {key}: {fmt_any(conditions[key])}")
    values = rationale.get("values")
    if isinstance(values, Mapping) and values:
        lines.append("Recorded indicator values:")
        for key in sorted(values):
            lines.append(f"- {key}: {fmt_any(values[key])}")
    return lines


def _confidence_line(facts: Mapping[str, Any], rationale: Mapping[str, Any]) -> str:
    conf = rationale.get("confidence") if isinstance(rationale.get("confidence"), Mapping) else None
    if conf is not None:
        status = conf.get("status", "sufficient" if not conf.get("insufficient_data", True) else "insufficient_data")
        sample = conf.get("sample_size")
        minimum = conf.get("min_sample")
        if status == "insufficient_data" or conf.get("insufficient_data"):
            return (
                "Confidence: insufficient data "
                f"(sample size {fmt_any(sample)}, minimum {fmt_any(minimum)})"
            )
        return f"Confidence: {fmt_any(conf.get('confidence'))} (sample size {fmt_any(sample)})"
    if facts.get("confidence") is None:
        sample = facts.get("confidence_sample_size")
        if sample is not None:
            return f"Confidence: insufficient data (sample size {fmt_any(sample)})"
        return "Confidence: insufficient data (no confidence recorded)"
    return (
        f"Confidence: {fmt_any(facts.get('confidence'))} "
        f"(sample size {fmt_any(facts.get('confidence_sample_size'))})"
    )


def signal_fact_lines(facts: Mapping[str, Any]) -> list[str]:
    """Deterministic templated fact sheet from the stored signal fields."""
    lines: list[str] = []
    if facts.get("id") is not None:
        lines.append(f"Stored signal record #{fmt_any(facts.get('id'))}")
    strategy_name = facts.get("strategy_name")
    version = facts.get("strategy_version")
    if strategy_name is not None:
        suffix = f", strategy version {fmt_any(version)}" if version is not None else ""
        lines.append(f"Strategy: {fmt_any(strategy_name)}{suffix}")
    symbol = facts.get("symbol")
    timeframe = facts.get("timeframe")
    if symbol is not None or timeframe is not None:
        lines.append(
            f"Symbol: {fmt_any(symbol) if symbol is not None else 'not recorded'}, "
            f"timeframe: {fmt_any(timeframe) if timeframe is not None else 'not recorded'}"
        )
    if facts.get("direction") is not None or facts.get("status") is not None:
        lines.append(
            f"Direction: {fmt_any(facts.get('direction')) if facts.get('direction') is not None else 'not recorded'}, "
            f"status: {fmt_any(facts.get('status')) if facts.get('status') is not None else 'not recorded'}"
        )
    low, high = facts.get("entry_zone_low"), facts.get("entry_zone_high")
    if low is not None or high is not None:
        lines.append(f"Entry zone: {fmt_any(low)} to {fmt_any(high)}")
    if facts.get("entry_price") is not None:
        lines.append(f"Recorded entry price: {fmt_any(facts.get('entry_price'))}")
    if facts.get("stop_loss") is not None:
        lines.append(f"Stop loss: {fmt_any(facts.get('stop_loss'))}")
    targets = [
        (label, facts.get(key))
        for label, key in (("TP1", "tp1"), ("TP2", "tp2"), ("TP3", "tp3"))
        if facts.get(key) is not None
    ]
    if targets:
        lines.append(
            "Take-profit targets: " + ", ".join(f"{lbl} {fmt_any(v)}" for lbl, v in targets)
        )
    if facts.get("rr") is not None:
        lines.append(f"Planned reward-to-risk (TP1 vs stop): {fmt_any(facts.get('rr'))}")
    if facts.get("invalidation") is not None:
        lines.append(f"Invalidation level: {fmt_any(facts.get('invalidation'))}")
    if facts.get("expires_at") is not None:
        lines.append(f"Expires at: {fmt_any(facts.get('expires_at'))}")
    rationale = facts.get("rationale") if isinstance(facts.get("rationale"), Mapping) else {}
    lines.append(_confidence_line(facts, rationale))
    lines.extend(_rationale_lines(rationale))
    return lines


def build_signal_prompt(facts: Mapping[str, Any]) -> str:
    """Prompt text containing only the stored fields (JSON)."""
    payload = json.dumps(facts, sort_keys=True, indent=2, default=str)
    return (
        "Stored signal record (the only facts you may use):\n"
        f"{payload}\n\n"
        "Explain in plain language why this setup fired, where the stop and targets "
        "are, what would invalidate it, and what the confidence label means. Use only "
        "the fields above; do not add any number that is not in them."
    )


@dataclass(frozen=True)
class SignalExplanation:
    """Result of explaining one stored signal."""

    signal_id: int | None
    facts: dict[str, Any]
    fact_lines: tuple[str, ...]
    narrative: str | None
    text: str
    prompt: str
    unverified_numbers_removed: tuple[str, ...]
    warnings: tuple[str, ...]
    llm_used: bool
    disclaimer: str = DISCLAIMER

    def to_dict(self) -> dict[str, Any]:
        return {
            "signal_id": self.signal_id,
            "facts": self.facts,
            "fact_lines": list(self.fact_lines),
            "narrative": self.narrative,
            "text": self.text,
            "prompt": self.prompt,
            "unverified_numbers_removed": list(self.unverified_numbers_removed),
            "warnings": list(self.warnings),
            "llm_used": self.llm_used,
            "disclaimer": self.disclaimer,
        }


def explain_signal(
    signal: Any,
    *,
    llm: LLMClient | None = None,
    max_tokens: int | None = 400,
) -> SignalExplanation:
    """Explain a stored signal from its stored rationale/snapshot fields only."""
    facts = signal_facts(signal)
    lines = signal_fact_lines(facts)
    prompt = build_signal_prompt(facts)
    allowed = collect_stored_numbers(facts)
    warnings: list[str] = []
    removed: list[str] = []
    narrative: str | None = None
    if llm is not None:
        request = LLMRequest(
            system=DEFAULT_SYSTEM_PROMPT, prompt=prompt, max_tokens=max_tokens
        )
        response = llm.complete(request)
        raw = response.text or ""
        narrative, removed = sanitize_narrative(raw, allowed)
        if removed:
            warnings.append(
                "removed number(s) not present in the stored record: " + ", ".join(removed)
            )
        if not narrative.strip():
            narrative = None
            warnings.append("model returned no usable explanation; showing stored facts only")
    else:
        warnings.append("no language model configured; showing the templated stored facts only")

    parts = list(lines)
    if narrative:
        parts.append("")
        parts.append("Explanation:")
        parts.append(narrative)
    parts.append("")
    parts.append(DISCLAIMER)
    text = "\n".join(parts)
    return SignalExplanation(
        signal_id=int(facts["id"]) if facts.get("id") is not None else None,
        facts=facts,
        fact_lines=tuple(lines),
        narrative=narrative,
        text=text,
        prompt=prompt,
        unverified_numbers_removed=tuple(removed),
        warnings=tuple(warnings),
        llm_used=llm is not None,
    )


# ---------------------------------------------------------------------------
# Rejections
# ---------------------------------------------------------------------------

def _extract_rejection(rejection: Any) -> dict[str, Any]:
    """Whitelisted plain facts from any stored rejection / no-setup record."""
    if isinstance(rejection, Mapping):
        facts = {k: plain_value(v) for k, v in rejection.items() if k in REJECTION_FIELDS and v is not None}
        return facts
    facts: dict[str, Any] = {}
    for name in REJECTION_FIELDS:
        value = _field(rejection, name)
        if value is not None:
            facts[name] = plain_value(value)
    # StrategyDecision: reasons + filter_result
    filter_result = _field(rejection, "filter_result")
    if filter_result is not None:
        allowed = _field(filter_result, "allowed")
        if allowed is not None:
            facts["filter_allowed"] = bool(allowed)
        filter_reasons = _field(filter_result, "reasons")
        if filter_reasons:
            facts["filter_reasons"] = [plain_value(r) for r in filter_reasons]
        filter_details = _field(filter_result, "details")
        if filter_details:
            facts["filter_details"] = [plain_value(d) for d in filter_details]
    # OrderIntentDecision: risk rejections + decision fields
    risk_decision = _field(rejection, "risk_decision")
    if risk_decision is not None:
        rejections = _field(risk_decision, "rejections") or []
        codes = [_field(r, "code") for r in rejections]
        messages = [_field(r, "message") for r in rejections]
        codes = [plain_value(c) for c in codes if c is not None]
        messages = [plain_value(m) for m in messages if m is not None]
        if codes and "risk_rejection_codes" not in facts:
            facts["risk_rejection_codes"] = codes
        if messages:
            facts["risk_rejection_messages"] = messages
        for name in ("rr", "risk_amount", "risk_pct_actual", "notional", "quantity"):
            value = _field(risk_decision, name)
            if value is not None and name not in facts:
                facts[name] = plain_value(value)
    candidates = _field(rejection, "candidate")
    if candidates is not None:
        candidate_facts = {}
        for name in ("symbol", "direction", "strategy_id", "strategy_version", "timeframe", "reference_price", "stop_loss", "take_profit_1", "rr"):
            value = _field(candidates, name)
            if value is not None:
                candidate_facts[name] = plain_value(value)
        facts["candidate"] = candidate_facts
    return facts


# aliases mapping object attribute names to canonical stored names
_REJECTION_ALIASES = {
    "rejection_codes": "reasons",
    "codes": "reasons",
    "primary_code": "primary_reason",
    "reason": "primary_reason",
    "detail": "details",
    "message": "details",
}


def rejection_facts(rejection: Any) -> dict[str, Any]:
    """Normalised facts for one rejection record (keeps stored names/values)."""
    raw = _extract_rejection(rejection)
    if not raw:
        raise ValueError("rejection must be a stored rejection record or mapping")
    facts: dict[str, Any] = {}
    for key, value in raw.items():
        canonical = _REJECTION_ALIASES.get(key, key)
        if canonical == "reasons":
            items = value if isinstance(value, (list, tuple)) else [value]
            bucket = facts.setdefault("reasons", [])
            for item in items:
                if item not in bucket:
                    bucket.append(item)
        elif canonical in facts and canonical in ("primary_reason", "details"):
            if value not in (facts[canonical],):
                existing = facts[canonical]
                merged = existing if isinstance(existing, list) else [existing]
                merged.append(value)
                facts[canonical] = merged
        else:
            facts[canonical] = value
    return facts


def rejection_fact_lines(facts: Mapping[str, Any]) -> list[str]:
    """Templated lines describing why a setup/order was rejected."""
    lines: list[str] = []
    if facts.get("status") is not None:
        lines.append(f"Decision outcome: {fmt_any(facts.get('status'))}")
    if facts.get("setup_found") is not None:
        lines.append(f"Setup conditions met: {fmt_any(facts.get('setup_found'))}")
    contract = []
    if facts.get("strategy_id") is not None:
        contract.append(f"strategy {fmt_any(facts.get('strategy_id'))}")
    if facts.get("symbol") is not None:
        contract.append(f"symbol {fmt_any(facts.get('symbol'))}")
    if facts.get("timeframe") is not None:
        contract.append(f"timeframe {fmt_any(facts.get('timeframe'))}")
    if facts.get("direction") is not None:
        contract.append(f"direction {fmt_any(facts.get('direction'))}")
    if contract:
        lines.append("Record: " + ", ".join(contract))
    reasons = facts.get("reasons")
    if reasons:
        lines.append("Rejection reason(s): " + ", ".join(fmt_any(r) for r in reasons))
    if facts.get("primary_reason") is not None:
        lines.append(f"Primary reason: {fmt_any(facts.get('primary_reason'))}")
    if facts.get("filter_reasons"):
        lines.append(
            "Hard filter block(s): " + ", ".join(fmt_any(r) for r in facts.get("filter_reasons"))
        )
    if facts.get("risk_rejection_codes"):
        lines.append(
            "Risk gate rejection(s): "
            + ", ".join(fmt_any(c) for c in facts.get("risk_rejection_codes"))
        )
    if facts.get("risk_rejection_messages"):
        lines.append(
            "Risk gate detail: " + "; ".join(fmt_any(m) for m in facts.get("risk_rejection_messages"))
        )
    details = facts.get("details")
    if details:
        if isinstance(details, (list, tuple)):
            lines.append("Recorded detail: " + "; ".join(fmt_any(d) for d in details))
        else:
            lines.append(f"Recorded detail: {fmt_any(details)}")
    for label, key in (
        ("Planned reward-to-risk", "rr"),
        ("Entry price", "entry_price"),
        ("Stop loss", "stop_loss"),
        ("Take profit", "take_profit"),
        ("Quantity", "quantity"),
        ("Risk amount", "risk_amount"),
        ("Risk percent of equity", "risk_pct_actual"),
        ("Notional", "notional"),
    ):
        if facts.get(key) is not None:
            lines.append(f"{label}: {fmt_any(facts.get(key))}")
    candidate = facts.get("candidate")
    if isinstance(candidate, Mapping) and candidate:
        lines.append(
            "Candidate that was rejected: "
            + ", ".join(f"{k} {fmt_any(v)}" for k, v in sorted(candidate.items()))
        )
    if not lines:
        lines.append("No rejection reason was recorded.")
    return lines


@dataclass(frozen=True)
class RejectionExplanation:
    """Result of explaining one rejected setup / blocked order."""

    facts: dict[str, Any]
    fact_lines: tuple[str, ...]
    narrative: str | None
    text: str
    prompt: str
    unverified_numbers_removed: tuple[str, ...]
    warnings: tuple[str, ...]
    llm_used: bool
    disclaimer: str = DISCLAIMER

    def to_dict(self) -> dict[str, Any]:
        return {
            "facts": self.facts,
            "fact_lines": list(self.fact_lines),
            "narrative": self.narrative,
            "text": self.text,
            "prompt": self.prompt,
            "unverified_numbers_removed": list(self.unverified_numbers_removed),
            "warnings": list(self.warnings),
            "llm_used": self.llm_used,
            "disclaimer": self.disclaimer,
        }


def explain_rejection(
    rejection: Any,
    *,
    llm: LLMClient | None = None,
    max_tokens: int | None = 400,
) -> RejectionExplanation:
    """Explain why a setup was rejected or an order was blocked, from stored fields."""
    facts = rejection_facts(rejection)
    lines = rejection_fact_lines(facts)
    payload = json.dumps(facts, sort_keys=True, indent=2, default=str)
    prompt = (
        "Stored rejection record (the only facts you may use):\n"
        f"{payload}\n\n"
        "Explain in plain language why this setup did not become a trade, using only "
        "the reasons recorded above. Do not invent a different reason and do not add "
        "any number that is not in the record."
    )
    allowed = collect_stored_numbers(facts)
    warnings: list[str] = []
    removed: list[str] = []
    narrative: str | None = None
    if llm is not None:
        request = LLMRequest(system=DEFAULT_SYSTEM_PROMPT, prompt=prompt, max_tokens=max_tokens)
        response = llm.complete(request)
        narrative, removed = sanitize_narrative(response.text or "", allowed)
        if removed:
            warnings.append(
                "removed number(s) not present in the stored record: " + ", ".join(removed)
            )
        if not narrative.strip():
            narrative = None
            warnings.append("model returned no usable explanation; showing stored facts only")
    else:
        warnings.append("no language model configured; showing the templated stored facts only")

    parts = list(lines)
    if narrative:
        parts.extend(["", "Explanation:", narrative])
    parts.extend(["", DISCLAIMER])
    return RejectionExplanation(
        facts=facts,
        fact_lines=tuple(lines),
        narrative=narrative,
        text="\n".join(parts),
        prompt=prompt,
        unverified_numbers_removed=tuple(removed),
        warnings=tuple(warnings),
        llm_used=llm is not None,
    )


__all__ = [
    "DISCLAIMER",
    "REJECTION_FIELDS",
    "SIGNAL_FIELDS",
    "RejectionExplanation",
    "SignalExplanation",
    "build_signal_prompt",
    "explain_rejection",
    "explain_signal",
    "rejection_fact_lines",
    "rejection_facts",
    "signal_fact_lines",
    "signal_facts",
]
