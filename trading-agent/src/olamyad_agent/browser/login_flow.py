"""Manual login orchestration for the Olymptrade browser worker.

ARCHITECTURE.md B1: the human logs in themselves (dashboard live view of the
browser); the worker passes CAPTCHA/MFA by simply waiting. This module:

* opens the login page,
* polls for an authenticated marker (visible element on the logged-in shell),
* on success saves the session (cookies + storage state) through the injected
  encrypted session store,
* on timeout moves to ``NEEDS_LOGIN`` and emits a ``needs_reauth`` alert,
* detects a lost session mid-run (``ACTIVE -> NEEDS_LOGIN``) and emits the same
  alert once,
* never types into, clicks, or otherwise touches any login field, CAPTCHA or
  MFA control. There is no code path here that writes to a form.

State machine: ``NEEDS_LOGIN -> WAITING_FOR_HUMAN -> ACTIVE``,
``ACTIVE -> NEEDS_LOGIN`` on expiry, ``WAITING_FOR_HUMAN -> NEEDS_LOGIN`` on
timeout. The initial state is ``NEEDS_LOGIN`` (unknown session is treated as
logged out until a marker proves otherwise).
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Mapping, Protocol, runtime_checkable

from .driver import BrowserDriver, DriverUnavailableError
from .selectors import SELECTORS
from .status import AlertKind, AlertSink, BrowserAlert, emit_alert


class AuthState(str, Enum):
    ACTIVE = "active"
    NEEDS_LOGIN = "needs_login"
    WAITING_FOR_HUMAN = "waiting_for_human"


class ReauthRequiredError(Exception):
    """A flow needed an authenticated session but the session is logged out."""

    def __init__(self, alert: BrowserAlert) -> None:
        self.alert = alert
        super().__init__(alert.message)


@runtime_checkable
class SessionStorage(Protocol):
    """Anything with ``save(state)``; :class:`~.session_store.SessionStore` fits."""

    def save(self, state: Mapping[str, Any]) -> None: ...  # pragma: no cover - protocol


@dataclass(frozen=True)
class LoginConfig:
    login_url: str
    authenticated_markers: tuple[str, ...]
    login_form_markers: tuple[str, ...] = ()
    captcha_markers: tuple[str, ...] = ()
    poll_interval_s: float = 2.0
    timeout_s: float = 300.0

    def __post_init__(self) -> None:
        if not self.login_url:
            raise ValueError("login_url is required")
        if not self.authenticated_markers:
            raise ValueError("at least one authenticated marker is required")
        if self.poll_interval_s <= 0:
            raise ValueError("poll_interval_s must be positive")
        if self.timeout_s < 0:
            raise ValueError("timeout_s must be >= 0")


def default_login_config(
    login_url: str, *, poll_interval_s: float = 2.0, timeout_s: float = 300.0
) -> LoginConfig:
    """Login config using the named selector registry (unverified placeholders)."""
    return LoginConfig(
        login_url=login_url,
        authenticated_markers=(
            SELECTORS["account.balance"].selector,
            SELECTORS["account.user_menu"].selector,
        ),
        login_form_markers=(SELECTORS["login.form"].selector,),
        captcha_markers=(SELECTORS["login.captcha_marker"].selector,),
        poll_interval_s=poll_interval_s,
        timeout_s=timeout_s,
    )


@dataclass(frozen=True)
class AuthTransition:
    from_state: AuthState
    to_state: AuthState
    reason: str
    at: float
    alert: BrowserAlert | None = None


@dataclass(frozen=True)
class LoginResult:
    status: str  # "authenticated" | "timed_out"
    authenticated: bool
    state: AuthState
    waited_s: float
    polls: int
    human_action_required: str | None = None  # e.g. "captcha" (informational only)
    alert: BrowserAlert | None = None
    session_saved: bool = False


class LoginFlow:
    """Drives the manual-login state machine for one browser session."""

    def __init__(
        self,
        driver: BrowserDriver,
        config: LoginConfig,
        *,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
        alert_sink: AlertSink | None = None,
        session_storage: SessionStorage | None = None,
    ) -> None:
        self.driver = driver
        self.config = config
        fake_clock = getattr(driver, "clock", None)
        if fake_clock is not None and hasattr(fake_clock, "now") and hasattr(fake_clock, "sleep"):
            self._clock: Callable[[], float] = clock or fake_clock.now
            self._sleep: Callable[[float], None] = sleep or fake_clock.sleep
        else:
            self._clock = clock or time.monotonic
            self._sleep = sleep or time.sleep
        self.alert_sink = alert_sink
        self.session_storage = session_storage
        self.state: AuthState = AuthState.NEEDS_LOGIN
        self.history: list[AuthTransition] = []
        self.login_page_opens = 0

    # -- state machine -----------------------------------------------------

    def _transition(
        self,
        to_state: AuthState,
        reason: str,
        *,
        alert: BrowserAlert | None = None,
    ) -> AuthTransition | None:
        if to_state is self.state:
            return None
        transition = AuthTransition(
            from_state=self.state,
            to_state=to_state,
            reason=reason,
            at=self._clock(),
            alert=alert,
        )
        self.state = to_state
        self.history.append(transition)
        if alert is not None:
            emit_alert(self.alert_sink, alert)
        return transition

    # -- probes ------------------------------------------------------------

    def is_authenticated(self) -> bool:
        """True when any authenticated marker is present and visible."""
        if not self.driver.is_alive():
            return False
        for marker in self.config.authenticated_markers:
            element = self.driver.query(marker)
            if element is not None and element.visible:
                return True
        return False

    def captcha_present(self) -> bool:
        if not self.driver.is_alive():
            return False
        for marker in self.config.captcha_markers:
            element = self.driver.query(marker)
            if element is not None and element.visible:
                return True
        return False

    def on_login_page(self) -> bool:
        if not self.driver.is_alive():
            return False
        for marker in self.config.login_form_markers:
            element = self.driver.query(marker)
            if element is not None:
                return True
        return False

    def _needs_reauth_alert(self, reason: str, **extra: Any) -> BrowserAlert:
        payload = {"login_url": self.config.login_url, "reason": reason}
        payload.update(extra)
        return BrowserAlert(
            kind=AlertKind.NEEDS_REAUTH,
            severity="warning",
            message=(
                "The trading platform session needs a manual login. Open the browser live view "
                "on the dashboard and sign in yourself (including any CAPTCHA or 2FA); "
                "new orders stay paused until the session is active again."
            ),
            payload=payload,
        )

    # -- transitions -------------------------------------------------------

    def check_session(self) -> AuthState:
        """Probe the page and align the state machine with what it shows."""
        if self.is_authenticated():
            if self.state is not AuthState.ACTIVE:
                self._transition(AuthState.ACTIVE, "session verified")
            return self.state
        if self.state is AuthState.ACTIVE:
            self._transition(AuthState.NEEDS_LOGIN, "session marker missing")
        return self.state

    def mark_session_lost(self, reason: str = "session expired") -> BrowserAlert | None:
        """Called when a flow notices the session is gone mid-run.

        ``ACTIVE -> NEEDS_LOGIN`` and one ``needs_reauth`` alert. Repeated calls
        while already logged out are quiet (returns None).
        """
        if self.state is not AuthState.ACTIVE:
            return None
        alert = self._needs_reauth_alert(reason)
        self._transition(AuthState.NEEDS_LOGIN, reason, alert=alert)
        return alert

    def require_authenticated(self) -> None:
        """Raise :class:`ReauthRequiredError` (and pause) when the session is no longer active."""
        if self.is_authenticated():
            if self.state is not AuthState.ACTIVE:
                self._transition(AuthState.ACTIVE, "session verified")
            return
        alert = self.mark_session_lost("session not authenticated")
        if alert is None:
            alert = self._needs_reauth_alert("session not authenticated")
        raise ReauthRequiredError(alert)

    def open_login_page(self) -> None:
        """Navigate the browser to the login page for the human to use."""
        self.driver.open_url(self.config.login_url)
        self.login_page_opens += 1

    def save_session(self) -> bool:
        """Persist cookies + storage state through the injected encrypted store."""
        if self.session_storage is None:
            return False
        state = self.driver.get_storage_state()
        self.session_storage.save(state)
        return True

    # -- waiting -----------------------------------------------------------

    def _result(
        self,
        *,
        status: str,
        authenticated: bool,
        waited_s: float,
        polls: int,
        human_action_required: str | None,
        alert: BrowserAlert | None,
        session_saved: bool,
    ) -> LoginResult:
        return LoginResult(
            status=status,
            authenticated=authenticated,
            state=self.state,
            waited_s=waited_s,
            polls=polls,
            human_action_required=human_action_required,
            alert=alert,
            session_saved=session_saved,
        )

    def wait_for_human_login(
        self, *, timeout_s: float | None = None, save_session: bool = True
    ) -> LoginResult:
        """Open the login page and poll for the authenticated marker until timeout.

        The human logs in through the live view. Nothing is typed or clicked
        by this method. On timeout the state returns to ``NEEDS_LOGIN`` and a
        ``needs_reauth`` alert is emitted.
        """
        if not self.driver.is_alive():
            raise DriverUnavailableError("cannot wait for login: browser is not running")
        limit = self.config.timeout_s if timeout_s is None else float(timeout_s)
        if limit < 0:
            raise ValueError("timeout_s must be >= 0")

        if self.is_authenticated():
            self._transition(AuthState.ACTIVE, "already authenticated")
            return self._result(
                status="authenticated",
                authenticated=True,
                waited_s=0.0,
                polls=0,
                human_action_required=None,
                alert=None,
                session_saved=False,
            )

        self.open_login_page()
        self._transition(AuthState.WAITING_FOR_HUMAN, "login page opened; waiting for human")

        started = self._clock()
        deadline = started + limit
        polls = 0
        human_action: str | None = None
        while True:
            polls += 1
            if self.captcha_present():
                human_action = "captcha"
            if self.is_authenticated():
                waited = self._clock() - started
                self._transition(AuthState.ACTIVE, "human login completed")
                saved = (
                    self.save_session()
                    if save_session and self.session_storage is not None
                    else False
                )
                return self._result(
                    status="authenticated",
                    authenticated=True,
                    waited_s=waited,
                    polls=polls,
                    human_action_required=human_action,
                    alert=None,
                    session_saved=saved,
                )
            now = self._clock()
            if now >= deadline:
                break
            self._sleep(min(self.config.poll_interval_s, deadline - now))

        waited = self._clock() - started
        alert = self._needs_reauth_alert(
            "login not completed before timeout",
            waited_s=waited,
            human_action_required=human_action,
        )
        self._transition(AuthState.NEEDS_LOGIN, "login timed out", alert=alert)
        return self._result(
            status="timed_out",
            authenticated=False,
            waited_s=waited,
            polls=polls,
            human_action_required=human_action,
            alert=alert,
            session_saved=False,
        )

    def ensure_session(
        self, *, timeout_s: float | None = None, save_session: bool = True
    ) -> LoginResult:
        """Fast path: active if a marker is already visible, else wait for the human."""
        if not self.driver.is_alive():
            raise DriverUnavailableError("cannot ensure session: browser is not running")
        if self.is_authenticated():
            self._transition(AuthState.ACTIVE, "session active")
            return self._result(
                status="authenticated",
                authenticated=True,
                waited_s=0.0,
                polls=0,
                human_action_required=None,
                alert=None,
                session_saved=False,
            )
        return self.wait_for_human_login(timeout_s=timeout_s, save_session=save_session)


__all__ = [
    "AuthState",
    "AuthTransition",
    "LoginConfig",
    "LoginFlow",
    "LoginResult",
    "ReauthRequiredError",
    "SessionStorage",
    "default_login_config",
]
