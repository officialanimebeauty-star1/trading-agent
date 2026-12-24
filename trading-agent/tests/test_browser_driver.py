from __future__ import annotations

import inspect
import tempfile
import unittest
from pathlib import Path

from olamyad_agent.browser.driver import (
    BrowserDriver,
    DriverActionTimeoutError,
    DriverClosedError,
    DriverHealth,
    DriverUnavailableError,
    ElementInfo,
    FakeClock,
    FakeDriver,
    NetworkCapture,
    PlaywrightDriver,
    SelectorNotFoundError,
)


class TestFakeClock(unittest.TestCase):
    def test_sleep_advances_time_and_records(self) -> None:
        clock = FakeClock(start=10.0)
        self.assertEqual(clock.now(), 10.0)
        clock.sleep(2.5)
        self.assertEqual(clock.now(), 12.5)
        clock.advance(1.0)
        self.assertEqual(clock.now(), 13.5)
        self.assertEqual(clock.sleeps, [2.5])

    def test_negative_sleep_does_not_go_backwards(self) -> None:
        clock = FakeClock(start=10.0)
        clock.sleep(-5)
        self.assertEqual(clock.now(), 10.0)


class TestFakeDriverLifecycle(unittest.TestCase):
    def test_launch_close_and_health(self) -> None:
        driver = FakeDriver()
        self.assertFalse(driver.is_alive())
        self.assertFalse(driver.health_check().alive)
        driver.launch("/tmp/profile", headless=True, viewport=(1280, 720))
        self.assertTrue(driver.is_alive())
        self.assertTrue(driver.launched)
        self.assertEqual(driver.profile_dir, "/tmp/profile")
        self.assertEqual(driver.launch_options["viewport"], (1280, 720))
        health = driver.health_check()
        self.assertIsInstance(health, DriverHealth)
        self.assertTrue(health.alive)
        self.assertEqual(health.detail, "ok")
        driver.close()
        self.assertFalse(driver.is_alive())
        self.assertTrue(driver.closed)

    def test_launch_error_is_raised(self) -> None:
        driver = FakeDriver()
        driver.launch_error = DriverUnavailableError("chromium missing")
        with self.assertRaises(DriverUnavailableError):
            driver.launch("/tmp/profile")
        self.assertFalse(driver.is_alive())

    def test_crash_reports_unhealthy(self) -> None:
        driver = FakeDriver()
        driver.launch("/tmp/profile")
        driver.crash()
        self.assertFalse(driver.is_alive())
        health = driver.health_check()
        self.assertFalse(health.alive)
        self.assertIn("not running", health.detail)

    def test_actions_on_closed_driver_raise(self) -> None:
        driver = FakeDriver()
        with self.assertRaises(DriverClosedError):
            driver.open_url("https://platform.example.invalid")
        with self.assertRaises(DriverClosedError):
            driver.click("button")
        with self.assertRaises(DriverClosedError):
            driver.fill("input", "5")
        with self.assertRaises(DriverClosedError):
            driver.set_cookies([])

    def test_monotonic_uses_injected_clock(self) -> None:
        clock = FakeClock(start=500.0)
        driver = FakeDriver(clock=clock)
        self.assertEqual(driver.monotonic(), 500.0)
        clock.sleep(1.5)
        self.assertEqual(driver.monotonic(), 501.5)


class TestFakeDriverDom(unittest.TestCase):
    def setUp(self) -> None:
        self.driver = FakeDriver()
        self.driver.launch("/tmp/profile")

    def test_set_and_query_element(self) -> None:
        self.driver.set_element("#a", text="hello", tag="button", attributes={"data-x": "1"})
        info = self.driver.query("#a")
        self.assertIsInstance(info, ElementInfo)
        self.assertEqual(info.text, "hello")
        self.assertEqual(info.tag, "button")
        self.assertTrue(info.visible)
        self.assertEqual(info.attribute("data-x"), "1")
        self.assertEqual(info.attribute("missing", "fallback"), "fallback")
        self.assertIsNone(self.driver.query("#missing"))

    def test_query_all_and_append(self) -> None:
        self.driver.set_element(".row", text="first", attributes={"id": "1"})
        self.driver.set_element(".row", text="second", append=True)
        rows = self.driver.query_all(".row")
        self.assertEqual([r.text for r in rows], ["first", "second"])
        # replacing without append keeps one element
        self.driver.set_element(".row", text="only")
        self.assertEqual([r.text for r in self.driver.query_all(".row")], ["only"])

    def test_remove_element(self) -> None:
        self.driver.set_element("#a")
        self.driver.remove_element("#a")
        self.assertIsNone(self.driver.query("#a"))

    def test_click_records_and_invokes_handler(self) -> None:
        self.driver.set_element("#go", tag="button")
        seen: list[str] = []
        self.driver.click_handlers["#go"] = lambda d, sel: seen.append(sel)
        self.driver.click("#go")
        self.assertEqual(seen, ["#go"])
        self.assertEqual(self.driver.click_calls, ["#go"])

    def test_click_missing_or_hidden_raises(self) -> None:
        with self.assertRaises(SelectorNotFoundError):
            self.driver.click("#nope")
        self.driver.set_element("#hidden", visible=False)
        with self.assertRaises(SelectorNotFoundError) as ctx:
            self.driver.click("#hidden")
        self.assertEqual(ctx.exception.selector, "#hidden")
        self.assertEqual(self.driver.click_calls, [])

    def test_fill_updates_value(self) -> None:
        self.driver.set_element("input.amount", tag="input", value="")
        self.driver.fill("input.amount", "25")
        self.assertEqual(self.driver.element_value("input.amount"), "25")
        self.assertEqual(self.driver.fill_calls, [("input.amount", "25")])
        with self.assertRaises(SelectorNotFoundError):
            self.driver.fill("input.missing", "1")

    def test_open_url_and_page_builder(self) -> None:
        self.driver.page_builders["https://platform.example.invalid/login"] = lambda d: d.set_element(
            "form"
        )
        self.driver.open_url("https://platform.example.invalid/login")
        self.assertEqual(self.driver.current_url(), "https://platform.example.invalid/login")
        self.assertEqual(self.driver.opened_urls, ["https://platform.example.invalid/login"])
        self.assertIsNotNone(self.driver.query("form"))


class TestFakeDriverStorageAndNetwork(unittest.TestCase):
    def setUp(self) -> None:
        self.driver = FakeDriver()
        self.driver.launch("/tmp/profile")

    def test_storage_state_roundtrip_is_a_copy(self) -> None:
        state = {
            "cookies": [{"name": "sid", "value": "abc", "domain": ".example.invalid", "path": "/"}],
            "origins": [{"origin": "https://platform.example.invalid", "localStorage": [{"name": "k", "value": "v"}]}],
        }
        self.driver.set_storage_state(state)
        loaded = self.driver.get_storage_state()
        self.assertEqual(loaded, state)
        loaded["cookies"][0]["value"] = "mutated"
        self.assertEqual(self.driver.get_storage_state()["cookies"][0]["value"], "abc")
        self.assertEqual(self.driver.get_cookies()[0]["name"], "sid")

    def test_set_cookies_replaces(self) -> None:
        self.driver.set_cookies([{"name": "a", "value": "1", "domain": "x.invalid"}])
        self.assertEqual(len(self.driver.get_cookies()), 1)
        self.driver.set_cookies([])
        self.assertEqual(self.driver.get_cookies(), [])

    def test_network_capture_and_since_filter(self) -> None:
        clock = self.driver.clock
        first = self.driver.push_capture("https://x.invalid/api/quotes", {"quotes": []})
        clock.advance(5)
        second = self.driver.push_capture(
            "wss://x.invalid/ws/quotes", {"type": "quote"}, kind="websocket", status=101
        )
        self.assertIsInstance(first, NetworkCapture)
        self.assertTrue(second.is_json)
        self.assertEqual(len(self.driver.read_network()), 2)
        self.assertEqual(self.driver.read_network(since=first.ts + 1), [second])
        self.driver.clear_network()
        self.assertEqual(self.driver.read_network(), [])

    def test_capture_timestamps_follow_driver_clock(self) -> None:
        clock = self.driver.clock
        clock.advance(7)
        capture = self.driver.push_capture("https://x.invalid/api/quotes", {})
        self.assertEqual(capture.ts, clock.now())

    def test_screenshot_writes_file_and_returns_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "shot.png"
            data = self.driver.screenshot(str(path))
            self.assertTrue(path.exists())
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(len(self.driver.screenshots), 1)
        data2 = self.driver.screenshot()
        self.assertEqual(data, data2)


class TestDriverProtocolAndPlaywrightAdapter(unittest.TestCase):
    def test_fake_and_playwright_satisfy_protocol(self) -> None:
        self.assertIsInstance(FakeDriver(), BrowserDriver)
        self.assertIsInstance(PlaywrightDriver(), BrowserDriver)

    def test_protocol_surface_is_complete(self) -> None:
        required = {
            "launch",
            "close",
            "is_alive",
            "health_check",
            "monotonic",
            "open_url",
            "current_url",
            "query",
            "query_all",
            "click",
            "fill",
            "get_cookies",
            "set_cookies",
            "get_storage_state",
            "set_storage_state",
            "read_network",
            "clear_network",
            "screenshot",
        }
        for name in required:
            self.assertTrue(callable(getattr(FakeDriver, name)), name)
            self.assertTrue(callable(getattr(PlaywrightDriver, name)), name)

    def test_driver_module_has_no_top_level_playwright_import(self) -> None:
        import olamyad_agent.browser.driver as driver_module

        source = Path(inspect.getsourcefile(driver_module)).read_text()
        top_level = [
            line for line in source.splitlines() if line.startswith("import playwright") or line.startswith("from playwright")
        ]
        self.assertEqual(top_level, [])

    def test_playwright_launch_without_installed_backend_raises_cleanly(self) -> None:
        try:
            import playwright  # noqa: F401
        except Exception:
            driver = PlaywrightDriver()
            with tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(DriverUnavailableError):
                    driver.launch(str(Path(tmp) / "profile"))
            self.assertFalse(driver.is_alive())
            self.assertEqual(driver.read_network(), [])
        else:  # pragma: no cover - playwright is absent in the build sandbox
            self.skipTest("playwright is installed; lazy-import failure path not exercised")

    def test_playwright_closed_driver_raises_on_actions(self) -> None:
        driver = PlaywrightDriver()
        self.assertFalse(driver.is_alive())
        with self.assertRaises(DriverClosedError):
            driver.open_url("https://platform.example.invalid")
        with self.assertRaises(DriverClosedError):
            driver.click("button")
        with self.assertRaises(DriverClosedError):
            driver.fill("input", "1")
        with self.assertRaises(DriverClosedError):
            driver.screenshot()
        self.assertEqual(driver.current_url(), "")
        self.assertIsNone(driver.query("div"))

    def test_playwright_storage_state_before_launch_is_remembered(self) -> None:
        driver = PlaywrightDriver()
        state = {"cookies": [{"name": "a", "value": "b"}], "origins": []}
        driver.set_storage_state(state)
        self.assertEqual(driver._pending_storage, state)

    def test_playwright_read_network_since_filter(self) -> None:
        driver = PlaywrightDriver()
        c1 = NetworkCapture(url="u1", payload={}, ts=10.0)
        c2 = NetworkCapture(url="u2", payload={}, ts=20.0)
        driver._captures.extend([c1, c2])
        self.assertEqual(driver.read_network(), [c1, c2])
        self.assertEqual(driver.read_network(since=15.0), [c2])
        driver.clear_network()
        self.assertEqual(driver.read_network(), [])

    def test_driver_action_timeout_error_carries_action(self) -> None:
        err = DriverActionTimeoutError("click", "#go")
        self.assertEqual(err.action, "click")
        self.assertEqual(err.selector, "#go")
        self.assertIn("timed out", str(err))


if __name__ == "__main__":
    unittest.main()
