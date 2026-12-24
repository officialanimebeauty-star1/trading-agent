"""Browser driver abstraction for the Olymptrade browser worker (ARCHITECTURE.md Part B).

The browser layer never talks to Playwright directly. Every module above it
(session store, login flow, selectors, quote adapter, actions, status) talks to
the :class:`BrowserDriver` protocol. Two implementations exist:

* :class:`FakeDriver` - deterministic in-memory driver used by the test suite.
  No browser process, no network, no Playwright import. Inject
  :class:`FakeClock` to make polling deterministic.
* :class:`PlaywrightDriver` - adapter over ``playwright.sync_api`` (Chromium,
  persistent profile). Playwright is imported lazily inside ``launch()`` so
  this module imports cleanly on a machine without Playwright. The adapter is
  written against the Playwright sync API but has NOT been exercised in the
  build sandbox (no Playwright, no network): treat it as unverified until the
  first real run in the browser worker container (see docs/BROWSER_WORKER.md).

Network capture: the worker prefers the platform's own structured XHR /
WebSocket payloads over DOM scraping (ARCHITECTURE.md B1). The driver records
every JSON-ish response and WebSocket frame it sees as a
:class:`NetworkCapture`; the quote adapter (``quote_adapter.py``) decides what
each capture means.
"""

from __future__ import annotations

import copy
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence, runtime_checkable

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class BrowserDriverError(Exception):
    """Base class for driver-level failures."""


class DriverUnavailableError(BrowserDriverError):
    """The browser could not be launched or its backend is missing."""


class DriverClosedError(BrowserDriverError):
    """An operation was attempted on a closed or crashed driver."""


class SelectorNotFoundError(BrowserDriverError):
    """The selector matched no visible element."""

    def __init__(self, selector: str, message: str | None = None) -> None:
        self.selector = selector
        super().__init__(message or f"selector not found or not visible: {selector!r}")


class DriverActionTimeoutError(BrowserDriverError):
    """A browser action (click/fill/navigation) timed out."""

    def __init__(self, action: str, selector: str | None = None, message: str | None = None) -> None:
        self.action = action
        self.selector = selector
        target = f" on {selector!r}" if selector else ""
        super().__init__(message or f"{action}{target} timed out")


# ---------------------------------------------------------------------------
# Value objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ElementInfo:
    """Snapshot of one DOM element as the driver sees it."""

    selector: str
    tag: str = "div"
    text: str = ""
    visible: bool = True
    value: str | None = None
    attributes: Mapping[str, str] = field(default_factory=dict)

    def attribute(self, name: str, default: str | None = None) -> str | None:
        return self.attributes.get(name, default)


@dataclass(frozen=True)
class NetworkCapture:
    """One observed network response or WebSocket frame.

    ``ts`` is on the driver's monotonic clock (``driver.monotonic()``) so
    ordering and "since" filters never depend on wall-clock time. ``payload``
    is the decoded JSON value when the body/frame was JSON, else a string or
    ``None``.
    """

    url: str
    payload: Any = None
    method: str = "GET"
    status: int = 200
    kind: str = "xhr"  # xhr | fetch | websocket | document
    content_type: str = "application/json"
    ts: float = 0.0
    request_body: Any = None
    received_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def is_json(self) -> bool:
        return "json" in (self.content_type or "").lower() or isinstance(
            self.payload, (dict, list)
        )


@dataclass(frozen=True)
class DriverHealth:
    """Result of a driver liveness / responsiveness check."""

    alive: bool
    url: str = ""
    title: str = ""
    detail: str = ""
    checked_at: float = 0.0


@runtime_checkable
class BrowserDriver(Protocol):
    """The only surface the browser layer uses to reach a browser."""

    def launch(
        self,
        profile_dir: str,
        *,
        headless: bool = True,
        viewport: tuple[int, int] | None = None,
    ) -> None: ...

    def close(self) -> None: ...

    def is_alive(self) -> bool: ...

    def health_check(self) -> DriverHealth: ...

    def monotonic(self) -> float: ...

    def open_url(
        self,
        url: str,
        *,
        wait_until: str = "domcontentloaded",
        timeout_ms: int = 30_000,
    ) -> None: ...

    def current_url(self) -> str: ...

    def query(self, selector: str) -> ElementInfo | None: ...

    def query_all(self, selector: str) -> list[ElementInfo]: ...

    def click(self, selector: str, *, timeout_ms: int = 5_000) -> None: ...

    def fill(self, selector: str, value: str, *, timeout_ms: int = 5_000) -> None: ...

    def get_cookies(self) -> list[dict[str, Any]]: ...

    def set_cookies(self, cookies: Sequence[Mapping[str, Any]]) -> None: ...

    def get_storage_state(self) -> dict[str, Any]: ...

    def set_storage_state(self, state: Mapping[str, Any]) -> None: ...

    def read_network(self, *, since: float | None = None) -> list[NetworkCapture]: ...

    def clear_network(self) -> None: ...

    def screenshot(self, path: str | None = None) -> bytes: ...


# ---------------------------------------------------------------------------
# Deterministic clock for tests
# ---------------------------------------------------------------------------


class FakeClock:
    """Monotonic clock whose ``sleep`` advances time; shared by FakeDriver and flows."""

    def __init__(self, start: float = 1_000.0) -> None:
        self.time = float(start)
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.time

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(float(seconds))
        self.time += max(float(seconds), 0.0)

    def advance(self, seconds: float) -> None:
        self.time += float(seconds)


# ---------------------------------------------------------------------------
# Fake driver (tests)
# ---------------------------------------------------------------------------


class FakeDriver:
    """In-memory :class:`BrowserDriver` for tests.

    Elements live in ``self.elements`` (a list of :class:`ElementInfo`).
    ``query`` returns the first element with that selector; ``query_all``
    returns all of them. Tests mutate the page with :meth:`set_element`,
    :meth:`remove_element`, :meth:`push_capture`, and register
    ``click_handlers[selector] = fn(driver, selector)`` to simulate the UI
    reacting to a click. Every call is recorded in ``self.calls``.
    """

    def __init__(self, *, clock: FakeClock | None = None) -> None:
        self.clock = clock or FakeClock()
        self.alive = False
        self.launched = False
        self.launch_error: Exception | None = None
        self.closed = False
        self.profile_dir: str | None = None
        self.launch_options: dict[str, Any] = {}
        self.url = "about:blank"
        self.title = "Fake Page"
        self.elements: list[ElementInfo] = []
        self.cookies: list[dict[str, Any]] = []
        self.origins: list[dict[str, Any]] = []
        self.captures: list[NetworkCapture] = []
        self.screenshots: list[bytes] = []
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.click_calls: list[str] = []
        self.fill_calls: list[tuple[str, str]] = []
        self.opened_urls: list[str] = []
        # selector -> fn(driver, selector); called after the click is recorded.
        self.click_handlers: dict[str, Callable[["FakeDriver", str], None]] = {}
        self.global_click_handler: Callable[["FakeDriver", str], None] | None = None
        # url -> fn(driver); populates the page after navigation.
        self.page_builders: dict[str, Callable[["FakeDriver"], None]] = {}
        self._screenshot_bytes = b"\x89PNG\r\n\x1a\nFAKE-SCREENSHOT"

    # -- lifecycle ---------------------------------------------------------

    def launch(
        self,
        profile_dir: str,
        *,
        headless: bool = True,
        viewport: tuple[int, int] | None = None,
    ) -> None:
        self.calls.append(("launch", (profile_dir,), {"headless": headless, "viewport": viewport}))
        if self.launch_error is not None:
            raise self.launch_error
        self.launched = True
        self.alive = True
        self.closed = False
        self.profile_dir = profile_dir
        self.launch_options = {"headless": headless, "viewport": viewport}

    def close(self) -> None:
        self.calls.append(("close", (), {}))
        self.alive = False
        self.closed = True

    def crash(self) -> None:
        """Simulate the browser dying (watchdog / disconnect tests)."""
        self.alive = False

    def is_alive(self) -> bool:
        return bool(self.alive)

    def health_check(self) -> DriverHealth:
        self.calls.append(("health_check", (), {}))
        if self.alive:
            return DriverHealth(
                alive=True, url=self.url, title=self.title, detail="ok", checked_at=self.clock.time
            )
        return DriverHealth(
            alive=False,
            url=self.url,
            title=self.title,
            detail="browser not running",
            checked_at=self.clock.time,
        )

    def monotonic(self) -> float:
        return self.clock.now()

    def _require_alive(self) -> None:
        if not self.alive:
            raise DriverClosedError("driver is not running")

    # -- navigation / DOM --------------------------------------------------

    def open_url(
        self,
        url: str,
        *,
        wait_until: str = "domcontentloaded",
        timeout_ms: int = 30_000,
    ) -> None:
        self.calls.append(("open_url", (url,), {"wait_until": wait_until, "timeout_ms": timeout_ms}))
        self._require_alive()
        self.url = url
        self.opened_urls.append(url)
        builder = self.page_builders.get(url)
        if builder is not None:
            builder(self)

    def current_url(self) -> str:
        return self.url

    def query(self, selector: str) -> ElementInfo | None:
        self.calls.append(("query", (selector,), {}))
        for element in self.elements:
            if element.selector == selector:
                return element
        return None

    def query_all(self, selector: str) -> list[ElementInfo]:
        self.calls.append(("query_all", (selector,), {}))
        return [element for element in self.elements if element.selector == selector]

    def click(self, selector: str, *, timeout_ms: int = 5_000) -> None:
        self.calls.append(("click", (selector,), {"timeout_ms": timeout_ms}))
        self._require_alive()
        element = self.query(selector)
        if element is None or not element.visible:
            raise SelectorNotFoundError(selector)
        self.click_calls.append(selector)
        handler = self.click_handlers.get(selector) or self.global_click_handler
        if handler is not None:
            handler(self, selector)

    def fill(self, selector: str, value: str, *, timeout_ms: int = 5_000) -> None:
        self.calls.append(("fill", (selector, value), {"timeout_ms": timeout_ms}))
        self._require_alive()
        element = self.query(selector)
        if element is None or not element.visible:
            raise SelectorNotFoundError(selector)
        self.fill_calls.append((selector, value))
        updated = ElementInfo(
            selector=element.selector,
            tag=element.tag,
            text=element.text,
            visible=element.visible,
            value=str(value),
            attributes=dict(element.attributes),
        )
        self.elements = [e for e in self.elements if e.selector != selector]
        self.elements.append(updated)

    # -- page state helpers for tests -------------------------------------

    def set_element(
        self,
        selector: str,
        *,
        text: str = "",
        visible: bool = True,
        tag: str = "div",
        value: str | None = None,
        attributes: Mapping[str, str] | None = None,
        append: bool = False,
    ) -> ElementInfo:
        info = ElementInfo(
            selector=selector,
            tag=tag,
            text=text,
            visible=visible,
            value=value,
            attributes=dict(attributes or {}),
        )
        if not append:
            self.elements = [e for e in self.elements if e.selector != selector]
        self.elements.append(info)
        return info

    def remove_element(self, selector: str) -> None:
        self.elements = [e for e in self.elements if e.selector != selector]

    def element_value(self, selector: str) -> str | None:
        element = self.query(selector)
        return None if element is None else element.value

    # -- cookies / storage -------------------------------------------------

    def get_cookies(self) -> list[dict[str, Any]]:
        self.calls.append(("get_cookies", (), {}))
        return copy.deepcopy(self.cookies)

    def set_cookies(self, cookies: Sequence[Mapping[str, Any]]) -> None:
        self.calls.append(("set_cookies", (len(list(cookies)),), {}))
        self._require_alive()
        self.cookies = [dict(c) for c in cookies]

    def get_storage_state(self) -> dict[str, Any]:
        self.calls.append(("get_storage_state", (), {}))
        return {"cookies": copy.deepcopy(self.cookies), "origins": copy.deepcopy(self.origins)}

    def set_storage_state(self, state: Mapping[str, Any]) -> None:
        cookies = [dict(c) for c in state.get("cookies", [])]
        origins = [copy.deepcopy(dict(o)) for o in state.get("origins", [])]
        self.calls.append(("set_storage_state", (len(cookies), len(origins)), {}))
        self._require_alive()
        self.cookies = cookies
        self.origins = origins

    # -- network capture ---------------------------------------------------

    def push_capture(
        self,
        url: str,
        payload: Any = None,
        *,
        method: str = "GET",
        status: int = 200,
        kind: str = "xhr",
        content_type: str = "application/json",
        request_body: Any = None,
        ts: float | None = None,
    ) -> NetworkCapture:
        capture = NetworkCapture(
            url=url,
            payload=payload,
            method=method,
            status=status,
            kind=kind,
            content_type=content_type,
            ts=self.clock.now() if ts is None else ts,
            request_body=request_body,
        )
        self.captures.append(capture)
        return capture

    def read_network(self, *, since: float | None = None) -> list[NetworkCapture]:
        self.calls.append(("read_network", (), {"since": since}))
        if since is None:
            return list(self.captures)
        return [c for c in self.captures if c.ts >= since]

    def clear_network(self) -> None:
        self.calls.append(("clear_network", (), {}))
        self.captures.clear()

    def screenshot(self, path: str | None = None) -> bytes:
        self.calls.append(("screenshot", (path,), {}))
        if path:
            Path(path).write_bytes(self._screenshot_bytes)
        self.screenshots.append(self._screenshot_bytes)
        return self._screenshot_bytes


# ---------------------------------------------------------------------------
# Playwright adapter (lazy import, untested in the build sandbox)
# ---------------------------------------------------------------------------


class PlaywrightDriver:
    """Chromium adapter over ``playwright.sync_api`` with a persistent profile.

    Import of Playwright happens inside :meth:`launch`. This class is written
    to the documented sync API but has NOT been run in the build sandbox; the
    first real-container run must exercise launch, navigation, network
    capture, storage state restore and close (failure drills in
    docs/BROWSER_WORKER.md).
    """

    def __init__(self, *, headless: bool = True, slow_mo_ms: int = 0) -> None:
        self._default_headless = headless
        self._slow_mo_ms = slow_mo_ms
        self._playwright: Any = None
        self._context: Any = None
        self._page: Any = None
        self._captures: list[NetworkCapture] = []
        self._pending_storage: dict[str, Any] | None = None
        self._closed = False

    # -- lifecycle ---------------------------------------------------------

    def launch(
        self,
        profile_dir: str,
        *,
        headless: bool = True,
        viewport: tuple[int, int] | None = None,
    ) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:  # ImportError or a broken install
            raise DriverUnavailableError(
                "playwright is not available in this environment; "
                "install the browser worker dependencies to launch Chromium"
            ) from exc

        try:
            Path(profile_dir).mkdir(parents=True, exist_ok=True)
            self._playwright = sync_playwright().start()
            launch_kwargs: dict[str, Any] = {
                "user_data_dir": str(profile_dir),
                "headless": headless,
                "slow_mo": self._slow_mo_ms,
                "args": ["--disable-dev-shm-usage"],
            }
            if viewport is not None:
                launch_kwargs["viewport"] = {"width": viewport[0], "height": viewport[1]}
            self._context = self._playwright.chromium.launch_persistent_context(**launch_kwargs)
            self._context.set_default_timeout(15_000)
            self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
            self._attach_listeners(self._page)
            if self._pending_storage is not None:
                state, self._pending_storage = self._pending_storage, None
                self.set_storage_state(state)
            self._closed = False
        except DriverUnavailableError:
            raise
        except Exception as exc:
            self._safe_teardown()
            raise DriverUnavailableError(f"failed to launch Chromium: {exc}") from exc

    def _attach_listeners(self, page: Any) -> None:
        page.on("response", self._on_response)
        page.on("websocket", self._on_websocket)
        page.on("dialog", lambda dialog: dialog.dismiss())

    def _on_response(self, response: Any) -> None:
        try:
            headers = response.headers or {}
            content_type = headers.get("content-type", "")
            if "json" not in content_type.lower():
                return
            payload = response.json()
            self._captures.append(
                NetworkCapture(
                    url=response.url,
                    payload=payload,
                    method=response.request.method if response.request else "GET",
                    status=response.status,
                    kind="xhr",
                    content_type=content_type,
                    ts=time.monotonic(),
                )
            )
        except Exception:
            # Listener must never raise into Playwright's event loop.
            return

    def _on_websocket(self, ws: Any) -> None:
        ws_url = getattr(ws, "url", "")

        def _on_frame(payload: Any) -> None:
            try:
                if isinstance(payload, (bytes, bytearray)):
                    payload = bytes(payload).decode("utf-8", errors="replace")
                decoded: Any = payload
                if isinstance(payload, str):
                    try:
                        decoded = json.loads(payload)
                    except ValueError:
                        decoded = payload
                self._captures.append(
                    NetworkCapture(
                        url=ws_url,
                        payload=decoded,
                        method="WS",
                        status=101,
                        kind="websocket",
                        content_type="application/json"
                        if isinstance(decoded, (dict, list))
                        else "text/plain",
                        ts=time.monotonic(),
                    )
                )
            except Exception:
                return

        try:
            ws.on("framereceived", _on_frame)
        except Exception:
            return

    def _safe_teardown(self) -> None:
        context, self._context = self._context, None
        playwright, self._playwright = self._playwright, None
        self._page = None
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:
                pass

    def close(self) -> None:
        self._closed = True
        self._captures.clear()
        self._safe_teardown()

    def is_alive(self) -> bool:
        if self._closed or self._context is None or self._page is None:
            return False
        try:
            return not self._page.is_closed()
        except Exception:
            return False

    def health_check(self) -> DriverHealth:
        checked = time.monotonic()
        if not self.is_alive():
            return DriverHealth(alive=False, detail="browser not running", checked_at=checked)
        try:
            assert self._page is not None
            value = self._page.evaluate("() => 1 + 1")
            alive = value == 2
            return DriverHealth(
                alive=alive,
                url=self._page.url,
                title=self._page.title(),
                detail="ok" if alive else "unexpected evaluate result",
                checked_at=checked,
            )
        except Exception as exc:
            return DriverHealth(alive=False, detail=str(exc), checked_at=checked)

    def monotonic(self) -> float:
        return time.monotonic()

    # -- navigation / DOM --------------------------------------------------

    def open_url(
        self,
        url: str,
        *,
        wait_until: str = "domcontentloaded",
        timeout_ms: int = 30_000,
    ) -> None:
        if not self.is_alive():
            raise DriverClosedError("driver is not running")
        try:
            self._page.goto(url, wait_until=wait_until, timeout=timeout_ms)
        except Exception as exc:
            if "Timeout" in type(exc).__name__:
                raise DriverActionTimeoutError("open_url", message=f"navigation to {url!r} timed out") from exc
            raise BrowserDriverError(f"navigation to {url!r} failed: {exc}") from exc

    def current_url(self) -> str:
        if not self.is_alive():
            return ""
        try:
            return self._page.url
        except Exception:
            return ""

    def _read_element(self, selector: str, handle: Any) -> ElementInfo:
        tag = "div"
        text = ""
        visible = False
        value: str | None = None
        attributes: dict[str, str] = {}
        try:
            tag = handle.evaluate("e => (e.tagName || '').toLowerCase()") or "div"
        except Exception:
            pass
        try:
            visible = bool(handle.is_visible())
        except Exception:
            visible = False
        try:
            text = handle.inner_text() if visible else ""
        except Exception:
            text = ""
        try:
            attributes = handle.evaluate(
                "e => Object.fromEntries(Array.from(e.attributes || [], a => [a.name, a.value]))"
            )
        except Exception:
            attributes = {}
        try:
            value = handle.evaluate("e => (typeof e.value === 'string' ? e.value : null)")
        except Exception:
            value = None
        return ElementInfo(
            selector=selector,
            tag=tag,
            text=text or "",
            visible=visible,
            value=value,
            attributes=attributes,
        )

    def query(self, selector: str) -> ElementInfo | None:
        if not self.is_alive():
            return None
        try:
            handle = self._page.query_selector(selector)
        except Exception:
            return None
        if handle is None:
            return None
        return self._read_element(selector, handle)

    def query_all(self, selector: str) -> list[ElementInfo]:
        if not self.is_alive():
            return []
        try:
            handles = self._page.query_selector_all(selector)
        except Exception:
            return []
        return [self._read_element(selector, handle) for handle in handles]

    def click(self, selector: str, *, timeout_ms: int = 5_000) -> None:
        if not self.is_alive():
            raise DriverClosedError("driver is not running")
        try:
            self._page.click(selector, timeout=timeout_ms)
        except Exception as exc:
            name = type(exc).__name__
            if "Timeout" in name:
                raise DriverActionTimeoutError("click", selector, str(exc) or None) from exc
            raise BrowserDriverError(f"click on {selector!r} failed: {exc}") from exc

    def fill(self, selector: str, value: str, *, timeout_ms: int = 5_000) -> None:
        if not self.is_alive():
            raise DriverClosedError("driver is not running")
        try:
            self._page.fill(selector, value, timeout=timeout_ms)
        except Exception as exc:
            name = type(exc).__name__
            if "Timeout" in name:
                raise DriverActionTimeoutError("fill", selector, str(exc) or None) from exc
            raise BrowserDriverError(f"fill on {selector!r} failed: {exc}") from exc

    # -- cookies / storage -------------------------------------------------

    def get_cookies(self) -> list[dict[str, Any]]:
        if not self.is_alive():
            return []
        try:
            return list(self._context.cookies())
        except Exception:
            return []

    def set_cookies(self, cookies: Sequence[Mapping[str, Any]]) -> None:
        if not self.is_alive():
            raise DriverClosedError("driver is not running")
        payload = [dict(c) for c in cookies]
        if payload:
            self._context.add_cookies(payload)

    def get_storage_state(self) -> dict[str, Any]:
        if not self.is_alive():
            return {"cookies": [], "origins": []}
        try:
            state = self._context.storage_state()
        except Exception:
            return {"cookies": [], "origins": []}
        return {"cookies": list(state.get("cookies", [])), "origins": list(state.get("origins", []))}

    def set_storage_state(self, state: Mapping[str, Any]) -> None:
        if self._context is None:
            # Remember the state and apply it as soon as the context exists.
            self._pending_storage = {
                "cookies": [dict(c) for c in state.get("cookies", [])],
                "origins": [copy.deepcopy(dict(o)) for o in state.get("origins", [])],
            }
            return
        cookies = [dict(c) for c in state.get("cookies", [])]
        if cookies:
            self._context.add_cookies(cookies)
        origins = [dict(o) for o in state.get("origins", [])]
        if origins:
            script = (
                "(() => { const data = %s;"
                " const match = data.find(o => o.origin === location.origin);"
                " if (!match) return;"
                " for (const item of match.localStorage || []) {"
                "   try { localStorage.setItem(item.name, item.value); } catch (e) {}"
                " } })();" % json.dumps(origins)
            )
            self._context.add_init_script(script)

    # -- network capture ---------------------------------------------------

    def read_network(self, *, since: float | None = None) -> list[NetworkCapture]:
        if since is None:
            return list(self._captures)
        return [c for c in self._captures if c.ts >= since]

    def clear_network(self) -> None:
        self._captures.clear()

    def screenshot(self, path: str | None = None) -> bytes:
        if not self.is_alive():
            raise DriverClosedError("driver is not running")
        try:
            data = self._page.screenshot(path=path, full_page=False) if path else self._page.screenshot()
            return bytes(data)
        except Exception as exc:
            raise BrowserDriverError(f"screenshot failed: {exc}") from exc


__all__ = [
    "BrowserDriver",
    "BrowserDriverError",
    "DriverActionTimeoutError",
    "DriverClosedError",
    "DriverHealth",
    "DriverUnavailableError",
    "ElementInfo",
    "FakeClock",
    "FakeDriver",
    "NetworkCapture",
    "PlaywrightDriver",
    "SelectorNotFoundError",
]
