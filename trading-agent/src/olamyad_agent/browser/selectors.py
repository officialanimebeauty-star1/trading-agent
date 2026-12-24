"""Named selector map for the Olymptrade web app + selector health check.

IMPORTANT: every selector below is an UNVERIFIED placeholder. No real
Olymptrade page was inspected while writing this module (the build sandbox has
no network or browser); the names and CSS are a stable vocabulary for the
flows and for the dashboard, and the real values must be captured from a
logged-in demo account and replaced during the B6 gate (see
docs/BROWSER_WORKER.md, "What must be verified against the real platform").
``SelectorSpec.verified`` is False for every entry until that is done.

A layout change that removes a critical selector makes
:func:`run_healthcheck` raise :class:`SelectorHealthError`. The action runner
runs the health check before every flow so a changed layout halts execution
before any order click.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from .driver import BrowserDriver, BrowserDriverError

REGISTRY_VERSION = "2026-12-23.unverified-placeholders"

# Values interpolated into selector templates must be plain identifiers so a
# caller-supplied value can never inject extra CSS.
_TEMPLATE_VALUE_RE = re.compile(r"^[A-Za-z0-9_.\-:]{1,64}$")


class SelectorTemplateError(BrowserDriverError):
    """A template parameter was rejected (would be unsafe inside a selector)."""


class SelectorHealthError(BrowserDriverError):
    """One or more critical selectors are missing: execution must halt."""

    def __init__(self, report: "SelectorHealthReport") -> None:
        self.report = report
        missing = ", ".join(f"{name} ({selector})" for name, selector in report.missing)
        super().__init__(
            f"selector health check failed: {len(report.missing)} critical selector(s) missing: {missing}"
        )


@dataclass(frozen=True)
class SelectorSpec:
    name: str
    selector: str
    page: str
    description: str
    critical: bool = True
    require_visible: bool = True
    verified: bool = False
    templated: bool = False


def _spec(
    name: str,
    selector: str,
    page: str,
    description: str,
    *,
    critical: bool = True,
    require_visible: bool = True,
    templated: bool = False,
) -> SelectorSpec:
    return SelectorSpec(
        name=name,
        selector=selector,
        page=page,
        description=description,
        critical=critical,
        require_visible=require_visible,
        verified=False,
        templated=templated,
    )


# ---------------------------------------------------------------------------
# Registry (UNVERIFIED placeholders - replace after inspecting a demo account)
# ---------------------------------------------------------------------------

_SELECTOR_LIST: tuple[SelectorSpec, ...] = (
    # -- login page (manual login only; nothing here is ever filled or clicked by the system)
    _spec(
        "login.form",
        "form[data-testid='login-form']",
        "login",
        "Login form container; its presence marks the manual login page.",
        critical=True,
    ),
    _spec(
        "login.email_field",
        "input[name='email']",
        "login",
        "Email field marker on the login page (detected only; never typed into).",
        critical=False,
    ),
    _spec(
        "login.submit_button",
        "button[data-testid='login-submit']",
        "login",
        "Submit button marker on the login page (detected only; never clicked by the worker).",
        critical=False,
    ),
    _spec(
        "login.captcha_marker",
        "[data-testid='captcha'], iframe[src*='captcha']",
        "login",
        "Any CAPTCHA widget; its presence is reported to the human, never solved.",
        critical=False,
    ),
    # -- application shell / authenticated markers
    _spec(
        "account.balance",
        "[data-testid='account-balance']",
        "account",
        "Account balance readout in the header; also an authenticated-session marker.",
        critical=True,
    ),
    _spec(
        "account.user_menu",
        "[data-testid='user-menu']",
        "account",
        "Logged-in user menu; authenticated-session marker.",
        critical=True,
    ),
    _spec(
        "account.mode_badge",
        "[data-testid='account-mode-badge']",
        "account",
        "Demo/live account badge (used to confirm the worker is on the demo account).",
        critical=False,
    ),
    # -- trading / order ticket
    _spec(
        "trading.order_form",
        "[data-testid='order-form']",
        "trading",
        "The order ticket container.",
        critical=True,
    ),
    _spec(
        "trading.asset_selector",
        "[data-testid='asset-selector']",
        "trading",
        "Opens the asset picker.",
        critical=True,
    ),
    _spec(
        "trading.asset_option",
        "[data-testid='asset-option'][data-symbol='{symbol}']",
        "trading",
        "One asset row inside the picker (templated by normalized symbol).",
        critical=True,
        templated=True,
    ),
    _spec(
        "trading.amount_input",
        "input[data-testid='trade-amount']",
        "trading",
        "Stake/amount input on the order ticket.",
        critical=True,
    ),
    _spec(
        "trading.expiry_selector",
        "[data-testid='expiry-select']",
        "trading",
        "Opens the expiry/term picker (fixed-time trades).",
        critical=False,
    ),
    _spec(
        "trading.expiry_option",
        "[data-testid='expiry-option'][data-seconds='{expiry_s}']",
        "trading",
        "One expiry choice inside the picker (templated by seconds).",
        critical=False,
        templated=True,
    ),
    _spec(
        "trading.stop_loss_input",
        "input[data-testid='trade-stop-loss']",
        "trading",
        "Stop-loss field (forex mode); must exist when an order sends a stop loss.",
        critical=False,
    ),
    _spec(
        "trading.take_profit_input",
        "input[data-testid='trade-take-profit']",
        "trading",
        "Take-profit field (forex mode); must exist when an order sends a take profit.",
        critical=False,
    ),
    _spec(
        "trading.buy_up_button",
        "button[data-testid='trade-up']",
        "trading",
        "Places an UP (long) order.",
        critical=True,
    ),
    _spec(
        "trading.buy_down_button",
        "button[data-testid='trade-down']",
        "trading",
        "Places a DOWN (short) order.",
        critical=True,
    ),
    # -- positions
    _spec(
        "positions.panel",
        "[data-testid='positions-panel']",
        "positions",
        "Open positions panel container.",
        critical=True,
    ),
    _spec(
        "positions.row",
        "[data-testid='position-row']",
        "positions",
        "One open-position row (DOM fallback reader expects data-* attributes).",
        critical=False,
    ),
    _spec(
        "positions.row_by_id",
        "[data-testid='position-row'][data-position-id='{position_id}']",
        "positions",
        "One specific open position row.",
        critical=False,
        templated=True,
    ),
    _spec(
        "positions.close_button_by_id",
        "[data-testid='position-row'][data-position-id='{position_id}'] button[data-testid='close-position']",
        "positions",
        "Close button for one specific open position.",
        critical=False,
        templated=True,
    ),
    _spec(
        "positions.empty_state",
        "[data-testid='positions-empty']",
        "positions",
        "Shown when there are no open positions.",
        critical=False,
    ),
    # -- quotes (DOM fallback only; network capture is the primary source)
    _spec(
        "quotes.watchlist",
        "[data-testid='watchlist']",
        "quotes",
        "Watchlist container.",
        critical=True,
    ),
    _spec(
        "quotes.row",
        "[data-testid='quote-row']",
        "quotes",
        "One watchlist row (DOM fallback expects data-symbol/data-bid/data-ask).",
        critical=False,
    ),
)

SELECTORS: dict[str, SelectorSpec] = {spec.name: spec for spec in _SELECTOR_LIST}

# Selectors that are only meaningful on the login page; the default trading-page
# health check skips them.
LOGIN_PAGE_SELECTORS: frozenset[str] = frozenset(
    name for name, spec in SELECTORS.items() if spec.page == "login"
)

DEFAULT_HEALTHCHECK_NAMES: tuple[str, ...] = tuple(
    spec.name for spec in _SELECTOR_LIST if spec.critical and spec.page != "login"
)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def get_spec(name: str, registry: Mapping[str, SelectorSpec] | None = None) -> SelectorSpec:
    table = SELECTORS if registry is None else registry
    try:
        return table[name]
    except KeyError as exc:
        raise KeyError(f"unknown selector name: {name!r}") from exc


def render_selector(
    name: str,
    *,
    registry: Mapping[str, SelectorSpec] | None = None,
    **params: Any,
) -> str:
    """Render a (possibly templated) selector after validating every value."""
    spec = get_spec(name, registry)
    if not params:
        if spec.templated:
            raise SelectorTemplateError(f"selector {name!r} requires template parameters")
        return spec.selector
    for key, value in params.items():
        if not isinstance(value, (str, int)) or isinstance(value, bool):
            raise SelectorTemplateError(f"selector {name!r} parameter {key!r} has an invalid type")
        text = str(value)
        if not _TEMPLATE_VALUE_RE.match(text):
            raise SelectorTemplateError(
                f"selector {name!r} parameter {key!r} contains unsafe characters: {text!r}"
            )
        params[key] = text
    try:
        return spec.selector.format(**params)
    except KeyError as exc:
        raise SelectorTemplateError(f"selector {name!r} missing template parameter {exc}") from exc


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SelectorHealthReport:
    ok: bool
    checked_at: datetime
    page_url: str
    registry_version: str = REGISTRY_VERSION
    checked: tuple[str, ...] = ()
    missing: tuple[tuple[str, str], ...] = ()  # (name, selector) of critical misses
    warnings: tuple[tuple[str, str], ...] = ()  # (name, selector) of optional misses
    present: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checked_at": self.checked_at.isoformat(),
            "page_url": self.page_url,
            "registry_version": self.registry_version,
            "checked": list(self.checked),
            "present": list(self.present),
            "missing": [{"name": n, "selector": s} for n, s in self.missing],
            "warnings": [{"name": n, "selector": s} for n, s in self.warnings],
        }


def _check_one(driver: BrowserDriver, spec: SelectorSpec) -> bool:
    """True only when the selector is present (and visible if required).

    Any driver exception counts as a failed check so a crashed or hostile
    driver surfaces as SelectorHealthError (and a critical alert) before any
    click, rather than escaping the pre-check.
    """
    try:
        if not driver.is_alive():
            return False
        element = driver.query(spec.selector)
    except Exception:  # noqa: BLE001 - driver failure = selector not healthy
        return False
    if element is None:
        return False
    if spec.require_visible and not element.visible:
        return False
    return True


def run_healthcheck(
    driver: BrowserDriver,
    *,
    names: Sequence[str] | None = None,
    registry: Mapping[str, SelectorSpec] | None = None,
    raise_on_failure: bool = True,
    now: datetime | None = None,
) -> SelectorHealthReport:
    """Verify named selectors exist on the current page.

    ``names=None`` checks every critical selector outside the login page.
    A missing critical selector makes the report ``ok=False`` and, with
    ``raise_on_failure=True`` (default), raises :class:`SelectorHealthError`
    carrying the report. Missing non-critical selectors are reported as
    warnings only.
    """
    table = SELECTORS if registry is None else registry
    selected = list(DEFAULT_HEALTHCHECK_NAMES if names is None else names)
    checked: list[str] = []
    present: list[str] = []
    missing: list[tuple[str, str]] = []
    warnings: list[tuple[str, str]] = []

    for name in selected:
        spec = get_spec(name, table)
        checked.append(name)
        if _check_one(driver, spec):
            present.append(name)
        elif spec.critical:
            missing.append((name, spec.selector))
        else:
            warnings.append((name, spec.selector))

    report = SelectorHealthReport(
        ok=not missing,
        checked_at=now or datetime.now(timezone.utc),
        page_url=driver.current_url(),
        checked=tuple(checked),
        missing=tuple(missing),
        warnings=tuple(warnings),
        present=tuple(present),
    )
    if not report.ok and raise_on_failure:
        raise SelectorHealthError(report)
    return report


def ensure_selectors(
    driver: BrowserDriver,
    names: Sequence[str],
    *,
    registry: Mapping[str, SelectorSpec] | None = None,
) -> SelectorHealthReport:
    """Convenience wrapper: raise if any of ``names`` are missing (always raises)."""
    return run_healthcheck(driver, names=names, registry=registry, raise_on_failure=True)


__all__ = [
    "DEFAULT_HEALTHCHECK_NAMES",
    "LOGIN_PAGE_SELECTORS",
    "REGISTRY_VERSION",
    "SELECTORS",
    "SelectorHealthError",
    "SelectorHealthReport",
    "SelectorSpec",
    "SelectorTemplateError",
    "ensure_selectors",
    "get_spec",
    "render_selector",
    "run_healthcheck",
]
