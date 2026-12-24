from __future__ import annotations

import unittest

from olamyad_agent.browser.driver import FakeClock, FakeDriver
from olamyad_agent.browser.status import (
    AlertKind,
    BrowserAlert,
    CollectingAlertSink,
    ConnectionState,
    ConnectionWatchdog,
    EntriesHaltedError,
)


class TestAlertObjects(unittest.TestCase):
    def test_alert_as_dict_and_kind_coercion(self) -> None:
        alert = BrowserAlert(kind="needs_reauth", message="log in again", payload={"a": 1})
        self.assertIs(alert.kind, AlertKind.NEEDS_REAUTH)
        self.assertEqual(alert.severity, "warning")
        data = alert.as_dict()
        self.assertEqual(data["kind"], "needs_reauth")
        self.assertEqual(data["payload"], {"a": 1})
        self.assertIn("ts", data)

    def test_collecting_sink_filters_by_kind(self) -> None:
        sink = CollectingAlertSink()
        sink.emit(BrowserAlert(AlertKind.NEEDS_REAUTH, "a"))
        sink.emit(BrowserAlert(AlertKind.BROWSER_DISCONNECTED, "b", severity="critical"))
        self.assertEqual(len(sink), 2)
        self.assertEqual(len(sink.of_kind(AlertKind.NEEDS_REAUTH)), 1)
        self.assertEqual(len(sink.of_kind("browser_disconnected")), 1)
        sink.clear()
        self.assertEqual(len(sink), 0)


class TestWatchdogStates(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock(start=100.0)
        self.sink = CollectingAlertSink()
        self.transitions = []
        self.watchdog = ConnectionWatchdog(
            heartbeat_interval_s=5.0,
            missed_heartbeats=3,
            clock=self.clock.now,
            alert_sink=self.sink,
            on_transition=self.transitions.append,
        )

    def test_initially_disconnected_and_entries_blocked(self) -> None:
        self.assertIs(self.watchdog.state, ConnectionState.DISCONNECTED)
        self.assertFalse(self.watchdog.entries_allowed)
        with self.assertRaises(EntriesHaltedError) as ctx:
            self.watchdog.require_entries_allowed()
        self.assertIs(ctx.exception.state, ConnectionState.DISCONNECTED)

    def test_connect_allows_entries(self) -> None:
        transition = self.watchdog.connect()
        self.assertIsNotNone(transition)
        self.assertIs(self.watchdog.state, ConnectionState.CONNECTED)
        self.assertTrue(self.watchdog.entries_allowed)
        self.watchdog.require_entries_allowed()  # no raise
        self.assertEqual(self.watchdog.last_heartbeat_at, 100.0)
        self.assertEqual(len(self.sink), 0)

    def test_alive_evaluation_records_heartbeat_and_connects(self) -> None:
        self.clock.advance(3)
        transition = self.watchdog.evaluate(alive=True)
        self.assertIsNotNone(transition)
        self.assertIs(self.watchdog.state, ConnectionState.CONNECTED)
        self.assertEqual(self.watchdog.last_heartbeat_at, 103.0)
        self.clock.advance(4)
        self.assertIsNone(self.watchdog.evaluate(alive=True))  # already connected
        self.assertEqual(self.watchdog.last_heartbeat_at, 107.0)

    def test_dead_browser_halts_and_emits_one_critical_alert(self) -> None:
        self.watchdog.connect()
        self.clock.advance(1)
        transition = self.watchdog.evaluate(
            alive=False, open_positions=["pos-1", "pos-2"], detail="page crashed"
        )
        self.assertIsNotNone(transition)
        self.assertIs(self.watchdog.state, ConnectionState.HALTED)
        self.assertFalse(self.watchdog.entries_allowed)
        self.assertEqual(len(self.sink), 1)
        alert = self.sink.alerts[0]
        self.assertIs(alert.kind, AlertKind.BROWSER_DISCONNECTED)
        self.assertEqual(alert.severity, "critical")
        self.assertTrue(alert.payload["new_entries_halted"])
        self.assertEqual(alert.payload["open_positions"], ["pos-1", "pos-2"])
        self.assertEqual(alert.payload["positions_held_by"], "platform")
        self.assertIn("pos-1", alert.message)
        self.assertIn("halted", alert.message.lower())
        with self.assertRaises(EntriesHaltedError):
            self.watchdog.require_entries_allowed()

    def test_repeated_failures_do_not_repeat_the_alert(self) -> None:
        self.watchdog.connect()
        self.watchdog.evaluate(alive=False)
        self.assertIsNone(self.watchdog.evaluate(alive=False))
        self.assertIsNone(self.watchdog.evaluate(alive=False))
        self.assertEqual(len(self.sink), 1)
        self.assertEqual(len(self.watchdog.transitions), 2)  # connect + halt

    def test_disconnect_without_positions_mentions_none(self) -> None:
        self.watchdog.connect()
        self.watchdog.evaluate(alive=False)
        alert = self.sink.alerts[0]
        self.assertEqual(alert.payload["open_positions"], [])
        self.assertIn("No open positions", alert.message)

    def test_reconnect_after_halt_clears_reason(self) -> None:
        self.watchdog.connect()
        self.watchdog.evaluate(alive=False, open_positions=["pos-1"])
        self.clock.advance(2)
        transition = self.watchdog.evaluate(alive=True)
        self.assertEqual(transition.from_state, ConnectionState.HALTED)
        self.assertEqual(transition.to_state, ConnectionState.CONNECTED)
        self.assertIsNone(self.watchdog.halt_reason)
        self.assertTrue(self.watchdog.entries_allowed)
        self.assertEqual(len(self.sink), 1)  # recovery produces no alert

    def test_failure_while_disconnected_is_quiet(self) -> None:
        self.assertIsNone(self.watchdog.evaluate(alive=False))
        self.assertIs(self.watchdog.state, ConnectionState.DISCONNECTED)
        self.assertEqual(len(self.sink), 0)

    def test_staleness_halts_after_timeout(self) -> None:
        self.watchdog.connect()  # heartbeat at t=100
        self.clock.advance(14.9)
        self.assertIsNone(self.watchdog.check_staleness())
        self.clock.advance(0.1)
        transition = self.watchdog.check_staleness()
        self.assertIsNotNone(transition)
        self.assertIs(self.watchdog.state, ConnectionState.HALTED)
        self.assertEqual(len(self.sink), 1)
        self.assertIs(self.sink.alerts[0].kind, AlertKind.BROWSER_UNRESPONSIVE)
        self.assertIn("no heartbeat", self.sink.alerts[0].message)
        self.assertIsNone(self.watchdog.check_staleness())  # no repeat

    def test_heartbeat_resets_staleness_timer(self) -> None:
        self.watchdog.connect()
        self.clock.advance(10)
        self.watchdog.record_heartbeat()
        self.clock.advance(10)
        self.assertIsNone(self.watchdog.check_staleness())
        self.assertEqual(self.watchdog.heartbeat_age_s(), 10.0)

    def test_record_heartbeat_from_halted_reconnects(self) -> None:
        self.watchdog.connect()
        self.watchdog.evaluate(alive=False)
        transition = self.watchdog.record_heartbeat(open_positions=["p1"])
        self.assertEqual(transition.to_state, ConnectionState.CONNECTED)
        self.assertEqual(self.watchdog.open_positions, ("p1",))

    def test_mark_disconnected_and_close(self) -> None:
        self.watchdog.connect()
        transition = self.watchdog.mark_disconnected("driver closed", open_positions=["p9"])
        self.assertIsNotNone(transition)
        self.assertIs(self.watchdog.state, ConnectionState.HALTED)
        self.assertEqual(self.sink.alerts[0].payload["open_positions"], ["p9"])
        # calling again is quiet
        self.assertIsNone(self.watchdog.mark_disconnected("again"))
        self.assertEqual(len(self.sink), 1)
        closed = self.watchdog.close()
        self.assertIs(closed.to_state, ConnectionState.DISCONNECTED)
        self.assertIsNone(self.watchdog.last_heartbeat_at)
        self.assertEqual(len(self.sink), 1)  # clean close generates no alert

    def test_close_from_halted_is_quiet(self) -> None:
        self.watchdog.connect()
        self.watchdog.mark_disconnected()
        self.watchdog.close()
        self.assertIs(self.watchdog.state, ConnectionState.DISCONNECTED)
        self.assertEqual(len(self.sink), 1)

    def test_transition_callback_and_history(self) -> None:
        self.watchdog.connect()
        self.watchdog.evaluate(alive=False)
        self.watchdog.evaluate(alive=True)
        self.assertEqual(len(self.transitions), 3)
        self.assertEqual(
            [(t.from_state, t.to_state) for t in self.transitions],
            [
                (ConnectionState.DISCONNECTED, ConnectionState.CONNECTED),
                (ConnectionState.CONNECTED, ConnectionState.HALTED),
                (ConnectionState.HALTED, ConnectionState.CONNECTED),
            ],
        )
        self.assertEqual(len(self.watchdog.transitions), 3)

    def test_constructor_validation(self) -> None:
        with self.assertRaises(ValueError):
            ConnectionWatchdog(heartbeat_interval_s=0)
        with self.assertRaises(ValueError):
            ConnectionWatchdog(missed_heartbeats=0)

    def test_driver_crash_driven_watchdog_flow(self) -> None:
        driver = FakeDriver(clock=self.clock)
        driver.launch("/tmp/profile")
        watchdog = ConnectionWatchdog(clock=self.clock.now, alert_sink=self.sink)
        watchdog.evaluate(alive=driver.health_check().alive)
        self.assertTrue(watchdog.entries_allowed)
        driver.crash()
        watchdog.evaluate(alive=driver.health_check().alive, open_positions=["pos-1"])
        self.assertIs(watchdog.state, ConnectionState.HALTED)
        self.assertEqual(self.sink.alerts[0].payload["open_positions"], ["pos-1"])
        driver.launch("/tmp/profile")
        watchdog.evaluate(alive=driver.health_check().alive)
        self.assertTrue(watchdog.entries_allowed)


if __name__ == "__main__":
    unittest.main()
