"""Allowlisted browser UI flows for the Olymptrade worker (ARCHITECTURE.md B2).

There are exactly four flows, and they are the whole surface:

* ``place_order``    - set asset/amount/expiry/SL/TP and click UP or DOWN
* ``close_position`` - click the close button on one position row
* ``read_account``   - read balance + open positions
* ``read_quotes``    - read market quotes

:func:`execute` / :meth:`ActionRunner.execute` resolve the flow name through
:data:`FLOW_REGISTRY`; anything else raises :class:`FlowNotAllowedError`.
There is no withdrawal, transfer or deposit flow anywhere in this module.

Safety properties enforced here (B2/B4):

* pre-check: :func:`selectors.run_healthcheck` runs before every flow; a
  missing critical selector raises :class:`SelectorHealthError` before any
  order click (and emits a ``selector_health_failed`` alert);
* argument validation: symbol, amount bounds/decimals, expiry allowlist,
  positive SL/TP, safe ids;
* idempotency: an intent id is written to the :class:`IntentJournal` BEFORE
  the order/close click. A retry with the same intent id returns the verified
  result without clicking again; an unresolved (timed-out) intent is first
  re-checked against the platform's open positions and only re-clicked if the
  order is confirmed absent after a full re-check window;
* duplicate/conflict guard: by default one open position per symbol
  (``ActionLimits.max_positions_per_symbol``);
* read-back verification: after the click the runner polls the open positions
  until the position appears (size/direction/symbol match, and it was not
  there before the click) or disappears for a close; a timeout raises
  :class:`ExecutionVerificationError` and emits an alert with the intent id;
* optional ``entry_guard`` callable runs before any mutating flow: wire it to
  the kill switch / emergency stop and to
  :meth:`status.ConnectionWatchdog.require_entries_allowed`.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from ..risk.models import Direction
from .driver import BrowserDriver, BrowserDriverError
from .quote_adapter import (
    QuoteAdapter,
    QuoteAdapterError,
    QuoteParseError,
    QuoteReadError,
    find_matching_position,
    normalize_symbol,
    parse_direction,
)
from .selectors import (
    SELECTORS,
    SelectorHealthError,
    SelectorSpec,
    render_selector,
    run_healthcheck,
)
from .status import AlertKind, AlertSink, BrowserAlert, emit_alert


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class ActionError(Exception):
    """Base class for browser action failures."""


class FlowNotAllowedError(ActionError):
    """The requested flow is not on the allowlist (or does not exist at all)."""


class InvalidFlowArgsError(ActionError):
    """Flow arguments failed validation before anything was clicked."""


class FlowStepError(ActionError):
    """A UI step before the order click failed (element missing, etc.)."""


class ActionBlockedError(ActionError):
    """A guard (kill switch / connection halt / conflict guard) blocked the flow."""


class IntentConflictError(ActionError):
    """An intent id was reused with different arguments."""


class ExecutionVerificationError(ActionError):
    """Read-back after the click did not confirm the expected effect."""

    def __init__(
        self,
        message: str,
        *,
        intent_id: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.intent_id = intent_id
        self.details = dict(details or {})
        super().__init__(message)


class DataReadError(ActionError):
    """A read flow (account/quotes) had no usable data."""


class IntentJournalError(ActionError):
    """The intent journal could not be read or written."""


# ---------------------------------------------------------------------------
# Allowlist
# ---------------------------------------------------------------------------


class FlowName:
    PLACE_ORDER = "place_order"
    CLOSE_POSITION = "close_position"
    READ_ACCOUNT = "read_account"
    READ_QUOTES = "read_quotes"


FORBIDDEN_FLOW_FRAGMENTS = (
    "withdraw",
    "withdrawal",
    "deposit",
    "transfer",
    "payout",
    "cashout",
    "cash_out",
    "bank",
    "card",
)

SYMBOL_RE = re.compile(r"^[A-Za-z0-9]{2,12}([/\-_][A-Za-z0-9]{2,12})?$")
POSITION_ID_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,64}$")
INTENT_ID_RE = re.compile(r"^[A-Za-z0-9_.:\-]{8,80}$")


@dataclass(frozen=True)
class ActionLimits:
    """Hard limits enforced by the worker regardless of what the caller asks."""

    min_amount: float = 1.0
    max_amount: float = 100.0
    amount_decimals: int = 2
    allowed_expiries: tuple[int, ...] = (30, 60, 120, 300)
    max_positions_per_symbol: int = 1
    max_open_positions: int | None = None
    verification_timeout_s: float = 5.0
    verification_poll_s: float = 0.25
    settle_timeout_s: float | None = None  # re-check window for an unresolved intent

    def __post_init__(self) -> None:
        if self.min_amount <= 0 or self.max_amount <= 0:
            raise ValueError("amount limits must be positive")
        if self.min_amount > self.max_amount:
            raise ValueError("min_amount cannot exceed max_amount")
        if self.amount_decimals < 0:
            raise ValueError("amount_decimals must be >= 0")
        if self.verification_timeout_s < 0 or self.verification_poll_s <= 0:
            raise ValueError("verification timing values are invalid")
        if self.max_positions_per_symbol < 1:
            raise ValueError("max_positions_per_symbol must be >= 1")
        if self.max_open_positions is not None and self.max_open_positions < 1:
            raise ValueError("max_open_positions must be >= 1")

    @property
    def effective_settle_timeout_s(self) -> float:
        if self.settle_timeout_s is not None:
            return self.settle_timeout_s
        return self.verification_timeout_s


# ---------------------------------------------------------------------------
# Intent journal (idempotency)
# ---------------------------------------------------------------------------

INTENT_RECORDED = "recorded"
INTENT_VERIFIED = "verified"
INTENT_UNVERIFIED = "unverified"


@dataclass(frozen=True)
class IntentRecord:
    intent_id: str
    flow: str
    args: dict[str, Any]
    status: str
    created_at: float
    updated_at: float
    detail: str = ""
    result: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent_id": self.intent_id,
            "flow": self.flow,
            "args": self.args,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "detail": self.detail,
            "result": self.result,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "IntentRecord":
        return cls(
            intent_id=str(data["intent_id"]),
            flow=str(data["flow"]),
            args=dict(data.get("args") or {}),
            status=str(data["status"]),
            created_at=float(data["created_at"]),
            updated_at=float(data["updated_at"]),
            detail=str(data.get("detail") or ""),
            result=None if data.get("result") is None else dict(data["result"]),
        )


class IntentJournal(Protocol):
    def get(self, intent_id: str) -> IntentRecord | None: ...

    def record(self, record: IntentRecord) -> None: ...

    def update(
        self,
        intent_id: str,
        *,
        status: str,
        at: float,
        detail: str = "",
        result: Mapping[str, Any] | None = None,
    ) -> IntentRecord: ...


class InMemoryIntentJournal:
    """Volatile journal for tests and single-process runs."""

    def __init__(self) -> None:
        self._records: dict[str, IntentRecord] = {}
        self.history: list[IntentRecord] = []
        self.events: list[tuple[str, str, float]] = []

    def get(self, intent_id: str) -> IntentRecord | None:
        return self._records.get(intent_id)

    def record(self, record: IntentRecord) -> None:
        if record.intent_id in self._records:
            raise IntentJournalError(f"intent {record.intent_id!r} already recorded")
        self._records[record.intent_id] = record
        self.history.append(record)
        self.events.append(("record", record.intent_id, record.created_at))

    def update(
        self,
        intent_id: str,
        *,
        status: str,
        at: float,
        detail: str = "",
        result: Mapping[str, Any] | None = None,
    ) -> IntentRecord:
        current = self._records.get(intent_id)
        if current is None:
            raise IntentJournalError(f"intent {intent_id!r} not recorded")
        updated = IntentRecord(
            intent_id=current.intent_id,
            flow=current.flow,
            args=dict(current.args),
            status=status,
            created_at=current.created_at,
            updated_at=at,
            detail=detail,
            result=None if result is None else dict(result),
        )
        self._records[intent_id] = updated
        self.history.append(updated)
        self.events.append((status, intent_id, at))
        return updated

    def all_records(self) -> list[IntentRecord]:
        return list(self._records.values())


class FileIntentJournal:
    """Append-only JSON-lines journal that survives a worker restart.

    Every ``record``/``update`` appends one line and fsyncs; loading replays
    the file with the last line per intent id winning. In production the same
    interface is backed by the ``orders``/``audit_log`` tables through the API
    layer; this file journal is the standalone-worker option.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._records: dict[str, IntentRecord] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise IntentJournalError(f"cannot read intent journal {self.path}: {exc}") from exc
        for number, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            try:
                record = IntentRecord.from_dict(json.loads(line))
            except Exception as exc:
                raise IntentJournalError(
                    f"intent journal {self.path} line {number} is corrupted: {exc}"
                ) from exc
            self._records[record.intent_id] = record

    def _append(self, record: IntentRecord) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record.to_dict(), separators=(",", ":"), sort_keys=True) + "\n"
        try:
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            raise IntentJournalError(f"cannot write intent journal {self.path}: {exc}") from exc

    def get(self, intent_id: str) -> IntentRecord | None:
        return self._records.get(intent_id)

    def record(self, record: IntentRecord) -> None:
        if record.intent_id in self._records:
            raise IntentJournalError(f"intent {record.intent_id!r} already recorded")
        self._append(record)
        self._records[record.intent_id] = record

    def update(
        self,
        intent_id: str,
        *,
        status: str,
        at: float,
        detail: str = "",
        result: Mapping[str, Any] | None = None,
    ) -> IntentRecord:
        current = self._records.get(intent_id)
        if current is None:
            raise IntentJournalError(f"intent {intent_id!r} not recorded")
        updated = IntentRecord(
            intent_id=current.intent_id,
            flow=current.flow,
            args=dict(current.args),
            status=status,
            created_at=current.created_at,
            updated_at=at,
            detail=detail,
            result=None if result is None else dict(result),
        )
        self._append(updated)
        self._records[intent_id] = updated
        return updated


# ---------------------------------------------------------------------------
# Flow registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FlowSpec:
    name: str
    description: str
    mutating: bool
    handler: Callable[..., "FlowResult"]
    precheck_selectors: tuple[str, ...]


@dataclass(frozen=True)
class FlowResult:
    flow: str
    intent_id: str | None
    ok: bool = True
    duplicate: bool = False
    verified: bool | None = None
    data: dict[str, Any] = field(default_factory=dict)
    detail: str = ""


# ---------------------------------------------------------------------------
# Argument validation
# ---------------------------------------------------------------------------


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _positive_money(value: Any, name: str) -> float:
    if not _is_number(value):
        raise InvalidFlowArgsError(f"{name} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise InvalidFlowArgsError(f"{name} must be a positive finite number, got {value!r}")
    return number


def _check_keys(raw: Mapping[str, Any], allowed: set[str], flow: str) -> None:
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise InvalidFlowArgsError(f"{flow}: unexpected arguments {unknown}")


def _clean_intent_id(value: Any) -> str:
    if value is None:
        return f"intent-{uuid.uuid4().hex}"
    if not isinstance(value, str) or not INTENT_ID_RE.match(value):
        raise InvalidFlowArgsError(
            "intent_id must be 8-80 chars of letters, digits, '_', '-', '.', ':'"
        )
    return value


def _clean_symbol(value: Any) -> str:
    if not isinstance(value, str) or not SYMBOL_RE.match(value.strip()):
        raise InvalidFlowArgsError(f"invalid symbol: {value!r}")
    return value.strip().upper()


def _clean_direction(value: Any) -> Direction:
    if not isinstance(value, str):
        raise InvalidFlowArgsError(f"direction must be 'up' or 'down', got {value!r}")
    try:
        direction = parse_direction(value)
    except QuoteParseError as exc:
        raise InvalidFlowArgsError(f"direction must be 'up' or 'down', got {value!r}") from exc
    return direction


def _format_number(value: float, decimals: int) -> str:
    text = f"{value:.{decimals}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def validate_place_order_args(raw: Mapping[str, Any], limits: ActionLimits) -> dict[str, Any]:
    """Validate place_order arguments; returns the canonical dict stored in the journal."""
    _check_keys(
        raw,
        {"symbol", "direction", "amount", "expiry_s", "stop_loss", "take_profit", "intent_id"},
        FlowName.PLACE_ORDER,
    )
    symbol = _clean_symbol(raw.get("symbol"))
    direction = _clean_direction(raw.get("direction"))
    amount = _positive_money(raw.get("amount"), "amount")
    if abs(round(amount, limits.amount_decimals) - amount) > 1e-9:
        raise InvalidFlowArgsError(
            f"amount {amount!r} has more than {limits.amount_decimals} decimal places"
        )
    if amount < limits.min_amount:
        raise InvalidFlowArgsError(f"amount {amount} is below the minimum {limits.min_amount}")
    if amount > limits.max_amount:
        raise InvalidFlowArgsError(f"amount {amount} is above the hard limit {limits.max_amount}")

    expiry_s = raw.get("expiry_s")
    if expiry_s is not None:
        if isinstance(expiry_s, bool) or not isinstance(expiry_s, int):
            raise InvalidFlowArgsError(f"expiry_s must be an integer number of seconds, got {expiry_s!r}")
        if expiry_s not in limits.allowed_expiries:
            raise InvalidFlowArgsError(
                f"expiry_s {expiry_s} is not in the allowed set {list(limits.allowed_expiries)}"
            )

    cleaned: dict[str, Any] = {
        "symbol": symbol,
        "direction": direction.value,
        "amount": amount,
        "expiry_s": expiry_s,
        "stop_loss": None,
        "take_profit": None,
    }
    for key in ("stop_loss", "take_profit"):
        value = raw.get(key)
        if value is not None:
            cleaned[key] = _positive_money(value, key)
    cleaned["intent_id"] = _clean_intent_id(raw.get("intent_id"))
    return cleaned


def validate_close_position_args(raw: Mapping[str, Any]) -> dict[str, Any]:
    _check_keys(raw, {"position_id", "intent_id"}, FlowName.CLOSE_POSITION)
    position_id = raw.get("position_id")
    if not isinstance(position_id, str) or not POSITION_ID_RE.match(position_id):
        raise InvalidFlowArgsError(
            "position_id must be 1-64 chars of letters, digits, '_', '-', '.', ':'"
        )
    return {"position_id": position_id, "intent_id": _clean_intent_id(raw.get("intent_id"))}


def validate_read_quotes_args(raw: Mapping[str, Any]) -> dict[str, Any]:
    _check_keys(raw, {"symbols"}, FlowName.READ_QUOTES)
    symbols = raw.get("symbols")
    if symbols is None:
        return {"symbols": None}
    if isinstance(symbols, str) or not isinstance(symbols, Sequence):
        raise InvalidFlowArgsError("symbols must be a list of symbol strings")
    cleaned = [_clean_symbol(s) for s in symbols]
    if not cleaned:
        raise InvalidFlowArgsError("symbols cannot be empty when provided")
    return {"symbols": cleaned}


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


class ActionRunner:
    """Executes allowlisted browser flows with health checks, idempotency and read-back."""

    def __init__(
        self,
        driver: BrowserDriver,
        *,
        adapter: QuoteAdapter | None = None,
        journal: IntentJournal | None = None,
        limits: ActionLimits | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
        wall_clock: Callable[[], float] = time.time,
        alert_sink: AlertSink | None = None,
        entry_guard: Callable[[], None] | None = None,
        registry: Mapping[str, SelectorSpec] | None = None,
    ) -> None:
        self.driver = driver
        self.adapter = adapter or QuoteAdapter()
        self.journal: IntentJournal = journal or InMemoryIntentJournal()
        self.limits = limits or ActionLimits()
        fake_clock = getattr(driver, "clock", None)
        if fake_clock is not None and hasattr(fake_clock, "now") and hasattr(fake_clock, "sleep"):
            self._clock: Callable[[], float] = clock or fake_clock.now
            self._sleep: Callable[[float], None] = sleep or fake_clock.sleep
        else:
            self._clock = clock or time.monotonic
            self._sleep = sleep or time.sleep
        self._wall_clock = wall_clock
        self.alert_sink = alert_sink
        self.entry_guard = entry_guard
        self.registry: Mapping[str, SelectorSpec] = registry or SELECTORS

    # -- public surface ----------------------------------------------------

    def allowed_flows(self) -> tuple[str, ...]:
        return tuple(sorted(FLOW_REGISTRY))

    def execute(self, flow: str, **args: Any) -> FlowResult:
        """Single entry point: resolve ``flow`` through the allowlist and run it."""
        spec = FLOW_REGISTRY.get(flow) if isinstance(flow, str) else None
        if spec is None:
            lowered = str(flow).lower()
            if any(token in lowered for token in FORBIDDEN_FLOW_FRAGMENTS):
                message = (
                    f"flow {flow!r} does not exist: this worker has no withdrawal, transfer "
                    "or deposit flow; only allowlisted flows can run"
                )
            else:
                message = (
                    f"flow {flow!r} is not in the allowlist; allowed flows: {sorted(FLOW_REGISTRY)}"
                )
            emit_alert(
                self.alert_sink,
                BrowserAlert(
                    kind=AlertKind.FLOW_REJECTED,
                    severity="warning",
                    message=message,
                    payload={"flow": str(flow), "allowed": sorted(FLOW_REGISTRY)},
                ),
            )
            raise FlowNotAllowedError(message)
        return spec.handler(self, **args)

    def place_order(
        self,
        *,
        symbol: str,
        direction: str,
        amount: float,
        expiry_s: int | None = None,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        intent_id: str | None = None,
    ) -> FlowResult:
        return _flow_place_order(
            self,
            symbol=symbol,
            direction=direction,
            amount=amount,
            expiry_s=expiry_s,
            stop_loss=stop_loss,
            take_profit=take_profit,
            intent_id=intent_id,
        )

    def close_position(self, *, position_id: str, intent_id: str | None = None) -> FlowResult:
        return _flow_close_position(self, position_id=position_id, intent_id=intent_id)

    def read_account(self) -> FlowResult:
        return _flow_read_account(self)

    def read_quotes(self, *, symbols: Sequence[str] | None = None) -> FlowResult:
        return _flow_read_quotes(self, symbols=symbols)

    # -- helpers -----------------------------------------------------------

    def _now_wall(self) -> float:
        return float(self._wall_clock())

    def _guard(self, flow: str) -> None:
        if self.entry_guard is None:
            return
        try:
            self.entry_guard()
        except Exception as exc:
            if isinstance(exc, ActionBlockedError):
                raise
            emit_alert(
                self.alert_sink,
                BrowserAlert(
                    kind=AlertKind.ENTRY_BLOCKED,
                    severity="warning",
                    message=f"{flow} blocked by guard: {exc}",
                    payload={"flow": flow, "reason": str(exc)},
                ),
            )
            raise ActionBlockedError(f"{flow} blocked: {exc}") from exc

    def _precheck(self, flow: str, names: Sequence[str]) -> None:
        try:
            run_healthcheck(self.driver, names=names, registry=self.registry, raise_on_failure=True)
        except SelectorHealthError as exc:
            emit_alert(
                self.alert_sink,
                BrowserAlert(
                    kind=AlertKind.SELECTOR_HEALTH_FAILED,
                    severity="critical",
                    message=f"selector health check failed before {flow}; flow halted: {exc}",
                    payload={
                        "flow": flow,
                        "missing": [{"name": n, "selector": s} for n, s in exc.report.missing],
                        "page_url": exc.report.page_url,
                    },
                ),
            )
            raise

    def _require_visible(self, name: str, **template: Any) -> str:
        selector = render_selector(name, registry=self.registry, **template)
        element = self.driver.query(selector)
        if element is None or not element.visible:
            raise FlowStepError(f"required element missing or not visible: {name} ({selector})")
        return selector

    def _wait_for_visible(
        self, selector: str, *, timeout_s: float | None = None, description: str = ""
    ) -> None:
        timeout = self.limits.verification_timeout_s if timeout_s is None else timeout_s
        deadline = self._clock() + timeout
        while True:
            element = self.driver.query(selector)
            if element is not None and element.visible:
                return
            now = self._clock()
            if now >= deadline:
                raise FlowStepError(f"element did not appear: {description or selector} ({selector})")
            self._sleep(min(self.limits.verification_poll_s, deadline - now))

    def _read_positions_safe(self, *, since: float | None = None) -> list[Any] | None:
        try:
            return self.adapter.read_positions(self.driver, since=since)
        except (QuoteReadError, QuoteParseError, BrowserDriverError):
            return None

    def _verify_placement(
        self,
        args: Mapping[str, Any],
        *,
        exclude_ids: set[str],
        timeout_s: float,
        since: float | None = None,
    ) -> Any | None:
        direction = Direction(args["direction"])
        deadline = self._clock() + timeout_s
        while True:
            positions = self._read_positions_safe(since=since)
            if positions is not None:
                match = find_matching_position(
                    positions,
                    symbol=args["symbol"],
                    direction=direction,
                    size=args["amount"],
                    exclude_ids=exclude_ids,
                )
                if match is not None:
                    return match
            now = self._clock()
            if now >= deadline:
                return None
            self._sleep(min(self.limits.verification_poll_s, max(deadline - now, 0.0)))

    def _verify_closed(self, position_id: str, *, timeout_s: float, since: float | None = None) -> bool:
        deadline = self._clock() + timeout_s
        while True:
            positions = self._read_positions_safe(since=since)
            if positions is not None and all(p.position_id != position_id for p in positions):
                return True
            now = self._clock()
            if now >= deadline:
                return False
            self._sleep(min(self.limits.verification_poll_s, max(deadline - now, 0.0)))

    def _verification_alert(
        self, flow: str, intent_id: str, message: str, details: Mapping[str, Any]
    ) -> BrowserAlert:
        alert = BrowserAlert(
            kind=AlertKind.EXECUTION_VERIFICATION_FAILED,
            severity="critical",
            message=message,
            payload={"flow": flow, "intent_id": intent_id, **details},
        )
        return emit_alert(self.alert_sink, alert)

    def _check_conflict(self, symbol: str, positions: Sequence[Any] | None) -> None:
        if positions is None:
            return
        key = normalize_symbol(symbol)
        same_symbol = [p for p in positions if normalize_symbol(p.symbol) == key]
        if len(same_symbol) >= self.limits.max_positions_per_symbol:
            raise ActionBlockedError(
                f"conflict guard: {len(same_symbol)} open position(s) already on {symbol} "
                f"(limit {self.limits.max_positions_per_symbol} per symbol)"
            )
        if (
            self.limits.max_open_positions is not None
            and len(positions) >= self.limits.max_open_positions
        ):
            raise ActionBlockedError(
                f"conflict guard: {len(positions)} open positions (limit {self.limits.max_open_positions})"
            )


# ---------------------------------------------------------------------------
# Flow: place_order
# ---------------------------------------------------------------------------


def _flow_place_order(runner: ActionRunner, **raw: Any) -> FlowResult:
    args = validate_place_order_args(raw, runner.limits)
    intent_id: str = args.pop("intent_id")
    direction = Direction(args["direction"])
    flow_name = FlowName.PLACE_ORDER

    existing = runner.journal.get(intent_id)
    if existing is not None:
        if existing.flow != flow_name or existing.args != args:
            raise IntentConflictError(
                f"intent {intent_id!r} was already recorded for a different place_order call"
            )
        if existing.status == INTENT_VERIFIED:
            return FlowResult(
                flow=flow_name,
                intent_id=intent_id,
                duplicate=True,
                verified=True,
                data=dict(existing.result or {}),
                detail="intent already verified; no new click",
            )

    runner._guard(flow_name)
    spec = FLOW_REGISTRY[flow_name]
    runner._precheck(flow_name, spec.precheck_selectors)

    # Unresolved earlier attempt (recorded / unverified): re-check before any new click.
    if existing is not None:
        found = runner._verify_placement(
            args,
            exclude_ids=set(),
            timeout_s=runner.limits.effective_settle_timeout_s,
        )
        if found is not None:
            result = {"position": found.to_dict(), "evidence": found.source}
            runner.journal.update(
                intent_id,
                status=INTENT_VERIFIED,
                at=runner._now_wall(),
                detail="unresolved intent confirmed on retry; no new click",
                result=result,
            )
            return FlowResult(
                flow=flow_name,
                intent_id=intent_id,
                duplicate=True,
                verified=True,
                data=result,
                detail="existing order found on retry; no new click",
            )
        runner.journal.update(
            intent_id,
            status=INTENT_RECORDED,
            at=runner._now_wall(),
            detail="retry after unresolved attempt: re-checked absent, retrying once",
        )

    baseline = runner._read_positions_safe() or []
    runner._check_conflict(args["symbol"], baseline)
    baseline_ids = {p.position_id for p in baseline}

    # Required optional fields must exist before the order click.
    if args["stop_loss"] is not None:
        runner._require_visible("trading.stop_loss_input")
    if args["take_profit"] is not None:
        runner._require_visible("trading.take_profit_input")

    # UI steps before the order click (none of these place an order).
    try:
        runner.driver.click(render_selector("trading.asset_selector", registry=runner.registry))
        asset_selector = render_selector(
            "trading.asset_option",
            registry=runner.registry,
            symbol=normalize_symbol(args["symbol"]),
        )
        runner._wait_for_visible(asset_selector, description=f"asset option {args['symbol']}")
        runner.driver.click(asset_selector)

        amount_selector = render_selector("trading.amount_input", registry=runner.registry)
        runner.driver.fill(
            amount_selector, _format_number(args["amount"], runner.limits.amount_decimals)
        )

        if args["expiry_s"] is not None:
            runner._require_visible("trading.expiry_selector")
            runner.driver.click(render_selector("trading.expiry_selector", registry=runner.registry))
            expiry_selector = render_selector(
                "trading.expiry_option",
                registry=runner.registry,
                expiry_s=str(int(args["expiry_s"])),
            )
            runner._wait_for_visible(expiry_selector, description=f"expiry {args['expiry_s']}s")
            runner.driver.click(expiry_selector)
        if args["stop_loss"] is not None:
            runner.driver.fill(
                render_selector("trading.stop_loss_input", registry=runner.registry),
                _format_number(args["stop_loss"], 8),
            )
        if args["take_profit"] is not None:
            runner.driver.fill(
                render_selector("trading.take_profit_input", registry=runner.registry),
                _format_number(args["take_profit"], 8),
            )
    except ActionError:
        raise
    except BrowserDriverError as exc:
        emit_alert(
            runner.alert_sink,
            BrowserAlert(
                kind=AlertKind.BROWSER_UNRESPONSIVE,
                severity="critical",
                message=f"place_order UI step failed before the order click: {exc}",
                payload={
                    "flow": flow_name,
                    "error": f"{type(exc).__name__}: {exc}",
                    "order_clicked": False,
                },
            ),
        )
        raise FlowStepError(f"place_order UI step failed before the order click: {exc}") from exc
    except Exception as exc:  # noqa: BLE001 - a driver raising unexpectedly must alert
        emit_alert(
            runner.alert_sink,
            BrowserAlert(
                kind=AlertKind.BROWSER_UNRESPONSIVE,
                severity="critical",
                message=f"place_order UI step failed before the order click: {exc}",
                payload={
                    "flow": flow_name,
                    "error": f"{type(exc).__name__}: {exc}",
                    "order_clicked": False,
                },
            ),
        )
        raise FlowStepError(f"place_order UI step failed before the order click: {exc}") from exc

    # Record the intent BEFORE the order click.
    now_wall = runner._now_wall()
    if existing is None:
        runner.journal.record(
            IntentRecord(
                intent_id=intent_id,
                flow=flow_name,
                args=dict(args),
                status=INTENT_RECORDED,
                created_at=now_wall,
                updated_at=now_wall,
            )
        )

    order_selector = render_selector(
        "trading.buy_up_button" if direction is Direction.LONG else "trading.buy_down_button",
        registry=runner.registry,
    )
    click_time = runner._clock()
    click_error: Exception | None = None
    try:
        runner.driver.click(order_selector)
    except Exception as exc:  # click may or may not have been dispatched
        click_error = exc

    position = runner._verify_placement(
        args,
        exclude_ids=baseline_ids,
        timeout_s=runner.limits.verification_timeout_s,
        since=click_time,
    )
    if position is not None:
        result = {"position": position.to_dict(), "evidence": position.source}
        runner.journal.update(
            intent_id,
            status=INTENT_VERIFIED,
            at=runner._now_wall(),
            detail=f"verified via {position.source}",
            result=result,
        )
        return FlowResult(
            flow=flow_name,
            intent_id=intent_id,
            verified=True,
            data=result,
            detail=f"verified via {position.source}",
        )

    detail = (
        f"order click raised {type(click_error).__name__}: {click_error}"
        if click_error is not None
        else f"no matching position appeared within {runner.limits.verification_timeout_s}s"
    )
    runner.journal.update(
        intent_id,
        status=INTENT_UNVERIFIED,
        at=runner._now_wall(),
        detail=detail,
    )
    runner._verification_alert(
        flow_name,
        intent_id,
        (
            f"place_order could not be verified ({detail}). Intent {intent_id} is marked "
            "unverified; new entries pause until it is reconciled. Check the platform before retrying."
        ),
        {
            "symbol": args["symbol"],
            "direction": args["direction"],
            "amount": args["amount"],
            "timeout_s": runner.limits.verification_timeout_s,
        },
    )
    raise ExecutionVerificationError(
        f"place_order verification failed for intent {intent_id}: {detail}",
        intent_id=intent_id,
        details={
            "symbol": args["symbol"],
            "direction": args["direction"],
            "amount": args["amount"],
            "click_error": None if click_error is None else str(click_error),
        },
    )


# ---------------------------------------------------------------------------
# Flow: close_position
# ---------------------------------------------------------------------------


def _flow_close_position(runner: ActionRunner, **raw: Any) -> FlowResult:
    args = validate_close_position_args(raw)
    position_id: str = args["position_id"]
    intent_id: str = args["intent_id"]
    flow_name = FlowName.CLOSE_POSITION
    stored_args = {"position_id": position_id}

    existing = runner.journal.get(intent_id)
    if existing is not None:
        if existing.flow != flow_name or existing.args != stored_args:
            raise IntentConflictError(
                f"intent {intent_id!r} was already recorded for a different close_position call"
            )
        if existing.status == INTENT_VERIFIED:
            return FlowResult(
                flow=flow_name,
                intent_id=intent_id,
                duplicate=True,
                verified=True,
                data=dict(existing.result or {"position_id": position_id, "closed": True}),
                detail="close already verified; no new click",
            )

    runner._guard(flow_name)
    spec = FLOW_REGISTRY[flow_name]
    runner._precheck(flow_name, spec.precheck_selectors)

    def _position_absent() -> bool | None:
        positions = runner._read_positions_safe()
        if positions is None:
            return None
        return all(p.position_id != position_id for p in positions)

    # Unresolved earlier attempt: if the position is already gone, it closed.
    if existing is not None:
        gone = _position_absent()
        if gone is True:
            result = {"position_id": position_id, "closed": True}
            runner.journal.update(
                intent_id,
                status=INTENT_VERIFIED,
                at=runner._now_wall(),
                detail="position already absent on retry; no new click",
                result=result,
            )
            return FlowResult(
                flow=flow_name,
                intent_id=intent_id,
                duplicate=True,
                verified=True,
                data=result,
                detail="position already closed; no new click",
            )
        # give the earlier close a settle window before considering a re-click
        if runner._verify_closed(
            position_id, timeout_s=runner.limits.effective_settle_timeout_s
        ):
            result = {"position_id": position_id, "closed": True}
            runner.journal.update(
                intent_id,
                status=INTENT_VERIFIED,
                at=runner._now_wall(),
                detail="position closed after earlier unresolved attempt; no new click",
                result=result,
            )
            return FlowResult(
                flow=flow_name,
                intent_id=intent_id,
                duplicate=True,
                verified=True,
                data=result,
                detail="position closed on re-check; no new click",
            )
        runner.journal.update(
            intent_id,
            status=INTENT_RECORDED,
            at=runner._now_wall(),
            detail="retry after unresolved close: re-checked still open, retrying once",
        )

    close_selector = render_selector(
        "positions.close_button_by_id", registry=runner.registry, position_id=position_id
    )
    try:
        element = runner.driver.query(close_selector)
    except ActionError:
        raise
    except Exception as exc:  # noqa: BLE001 - a driver raising unexpectedly must alert
        emit_alert(
            runner.alert_sink,
            BrowserAlert(
                kind=AlertKind.BROWSER_UNRESPONSIVE,
                severity="critical",
                message=f"close_position UI step failed before the close click: {exc}",
                payload={
                    "flow": flow_name,
                    "error": f"{type(exc).__name__}: {exc}",
                    "position_id": position_id,
                },
            ),
        )
        raise FlowStepError(f"close_position UI step failed: {exc}") from exc
    if element is None or not element.visible:
        absent = _position_absent()
        if absent is True:
            raise FlowStepError(
                f"position {position_id!r} is not open: nothing to close"
            )
        raise FlowStepError(
            f"close button for position {position_id!r} is missing or not visible"
        )

    now_wall = runner._now_wall()
    if existing is None:
        runner.journal.record(
            IntentRecord(
                intent_id=intent_id,
                flow=flow_name,
                args=stored_args,
                status=INTENT_RECORDED,
                created_at=now_wall,
                updated_at=now_wall,
            )
        )

    click_time = runner._clock()
    click_error: Exception | None = None
    try:
        runner.driver.click(close_selector)
    except Exception as exc:
        click_error = exc

    if runner._verify_closed(position_id, timeout_s=runner.limits.verification_timeout_s, since=click_time):
        result = {"position_id": position_id, "closed": True}
        runner.journal.update(
            intent_id,
            status=INTENT_VERIFIED,
            at=runner._now_wall(),
            detail="position absent after close click",
            result=result,
        )
        return FlowResult(
            flow=flow_name,
            intent_id=intent_id,
            verified=True,
            data=result,
            detail="position absent after close click",
        )

    detail = (
        f"close click raised {type(click_error).__name__}: {click_error}"
        if click_error is not None
        else f"position still open after {runner.limits.verification_timeout_s}s"
    )
    runner.journal.update(
        intent_id,
        status=INTENT_UNVERIFIED,
        at=runner._now_wall(),
        detail=detail,
    )
    runner._verification_alert(
        flow_name,
        intent_id,
        (
            f"close_position could not be verified ({detail}). Intent {intent_id} is marked "
            "unverified; check the platform positions before retrying."
        ),
        {"position_id": position_id, "timeout_s": runner.limits.verification_timeout_s},
    )
    raise ExecutionVerificationError(
        f"close_position verification failed for intent {intent_id}: {detail}",
        intent_id=intent_id,
        details={"position_id": position_id},
    )


# ---------------------------------------------------------------------------
# Flow: read_account
# ---------------------------------------------------------------------------


def _flow_read_account(runner: ActionRunner, **raw: Any) -> FlowResult:
    _check_keys(raw, set(), FlowName.READ_ACCOUNT)
    spec = FLOW_REGISTRY[FlowName.READ_ACCOUNT]
    runner._precheck(FlowName.READ_ACCOUNT, spec.precheck_selectors)
    try:
        snapshot = runner.adapter.read_account(runner.driver)
    except QuoteAdapterError as exc:
        raise DataReadError(f"read_account failed: {exc}") from exc
    return FlowResult(
        flow=FlowName.READ_ACCOUNT,
        intent_id=None,
        verified=None,
        data=snapshot.to_dict(),
        detail=f"balance + {len(snapshot.positions)} position(s) via {snapshot.source}",
    )


# ---------------------------------------------------------------------------
# Flow: read_quotes
# ---------------------------------------------------------------------------


def _flow_read_quotes(runner: ActionRunner, **raw: Any) -> FlowResult:
    args = validate_read_quotes_args(raw)
    spec = FLOW_REGISTRY[FlowName.READ_QUOTES]
    runner._precheck(FlowName.READ_QUOTES, spec.precheck_selectors)
    try:
        quotes = runner.adapter.read_quotes(runner.driver, symbols=args["symbols"])
    except QuoteAdapterError as exc:
        raise DataReadError(f"read_quotes failed: {exc}") from exc
    if not quotes:
        raise DataReadError("read_quotes found no quotes in network captures or DOM")
    data = {"quotes": {key: quote.to_dict() for key, quote in sorted(quotes.items())}}
    return FlowResult(
        flow=FlowName.READ_QUOTES,
        intent_id=None,
        verified=None,
        data=data,
        detail=f"{len(quotes)} quote(s)",
    )


FLOW_REGISTRY: dict[str, FlowSpec] = {
    FlowName.PLACE_ORDER: FlowSpec(
        name=FlowName.PLACE_ORDER,
        description="Set asset/amount/expiry/SL/TP and click UP or DOWN, then verify the position.",
        mutating=True,
        handler=_flow_place_order,
        precheck_selectors=(
            "trading.order_form",
            "trading.asset_selector",
            "trading.amount_input",
            "trading.buy_up_button",
            "trading.buy_down_button",
        ),
    ),
    FlowName.CLOSE_POSITION: FlowSpec(
        name=FlowName.CLOSE_POSITION,
        description="Click the close button on one open position and verify it is gone.",
        mutating=True,
        handler=_flow_close_position,
        precheck_selectors=("positions.panel",),
    ),
    FlowName.READ_ACCOUNT: FlowSpec(
        name=FlowName.READ_ACCOUNT,
        description="Read balance and open positions (network captures first, DOM fallback).",
        mutating=False,
        handler=_flow_read_account,
        precheck_selectors=("account.balance",),
    ),
    FlowName.READ_QUOTES: FlowSpec(
        name=FlowName.READ_QUOTES,
        description="Read quotes for the requested symbols (network captures first, DOM fallback).",
        mutating=False,
        handler=_flow_read_quotes,
        precheck_selectors=("quotes.watchlist",),
    ),
}

ALLOWED_FLOWS: frozenset[str] = frozenset(FLOW_REGISTRY)


def allowed_flows() -> tuple[str, ...]:
    return tuple(sorted(FLOW_REGISTRY))


def execute(runner: ActionRunner, flow: str, **args: Any) -> FlowResult:
    """Module-level convenience mirroring :meth:`ActionRunner.execute`."""
    return runner.execute(flow, **args)


__all__ = [
    "ALLOWED_FLOWS",
    "FLOW_REGISTRY",
    "FORBIDDEN_FLOW_FRAGMENTS",
    "INTENT_RECORDED",
    "INTENT_UNVERIFIED",
    "INTENT_VERIFIED",
    "ActionBlockedError",
    "ActionError",
    "ActionLimits",
    "ActionRunner",
    "DataReadError",
    "ExecutionVerificationError",
    "FileIntentJournal",
    "FlowName",
    "FlowNotAllowedError",
    "FlowResult",
    "FlowSpec",
    "FlowStepError",
    "InMemoryIntentJournal",
    "IntentConflictError",
    "IntentJournal",
    "IntentJournalError",
    "IntentRecord",
    "InvalidFlowArgsError",
    "allowed_flows",
    "execute",
    "validate_close_position_args",
    "validate_place_order_args",
    "validate_read_quotes_args",
]
