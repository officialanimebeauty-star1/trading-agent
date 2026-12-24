from __future__ import annotations

import inspect
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from olamyad_agent.browser import actions as actions_module
from olamyad_agent.browser.actions import (
    ALLOWED_FLOWS,
    FLOW_REGISTRY,
    INTENT_RECORDED,
    INTENT_UNVERIFIED,
    INTENT_VERIFIED,
    ActionBlockedError,
    ActionLimits,
    ActionRunner,
    DataReadError,
    ExecutionVerificationError,
    FileIntentJournal,
    FlowNotAllowedError,
    FlowStepError,
    InMemoryIntentJournal,
    IntentConflictError,
    IntentJournalError,
    IntentRecord,
    InvalidFlowArgsError,
    allowed_flows,
    validate_close_position_args,
    validate_place_order_args,
    validate_read_quotes_args,
)
from olamyad_agent.browser.driver import FakeClock, FakeDriver
from olamyad_agent.browser.quote_adapter import QuoteAdapter
from olamyad_agent.browser.selectors import (
    DEFAULT_HEALTHCHECK_NAMES,
    SELECTORS,
    SelectorHealthError,
    render_selector,
)
from olamyad_agent.browser.status import (
    AlertKind,
    CollectingAlertSink,
    ConnectionState,
    ConnectionWatchdog,
    EntriesHaltedError,
)
from tests.support import FIXTURES

BROWSER_FIXTURES = FIXTURES / "browser"
POSITIONS_URL = "https://platform.example.invalid/api/v1/positions"
ACCOUNT_URL = "https://platform.example.invalid/api/v1/account"
QUOTES_URL = "https://platform.example.invalid/api/v1/quotes"
TRADING_SYMBOL = "EURUSD"


def fixture(name: str) -> dict:
    return json.loads((BROWSER_FIXTURES / name).read_text())


class TimelineJournal(InMemoryIntentJournal):
    def __init__(self, timeline: list) -> None:
        super().__init__()
        self.timeline = timeline

    def record(self, record: IntentRecord) -> None:
        self.timeline.append(("journal-record", record.intent_id, record.status))
        super().record(record)

    def update(self, intent_id: str, **kwargs):
        self.timeline.append(("journal-" + kwargs["status"], intent_id))
        return super().update(intent_id, **kwargs)


class Harness:
    """Fake platform: trading page selectors, asset picker, order and close handlers."""

    def __init__(
        self,
        *,
        limits: ActionLimits | None = None,
        journal: InMemoryIntentJournal | None = None,
        entry_guard=None,
    ) -> None:
        self.clock = FakeClock(start=1_000.0)
        self.driver = FakeDriver(clock=self.clock)
        self.driver.launch("/tmp/browser-profile")
        self.timeline: list = []
        self.journal = journal or TimelineJournal(self.timeline)
        self.sink = CollectingAlertSink()
        self.limits = limits or ActionLimits(
            min_amount=1.0,
            max_amount=100.0,
            allowed_expiries=(30, 60, 120, 300),
            verification_timeout_s=1.0,
            verification_poll_s=0.25,
        )
        self.entry_guard = entry_guard

        for name in DEFAULT_HEALTHCHECK_NAMES:
            self.driver.set_element(SELECTORS[name].selector)

        self.asset_selector = SELECTORS["trading.asset_selector"].selector
        self.amount_selector = SELECTORS["trading.amount_input"].selector
        self.up_selector = SELECTORS["trading.buy_up_button"].selector
        self.down_selector = SELECTORS["trading.buy_down_button"].selector

        self.positions: list[dict] = []
        self.delayed: list[dict] = []
        self._next_id = 1
        self.land_orders = True
        self.land_delay_s = 0.0
        self.close_lands = True
        self.order_clicks = 0
        self.close_clicks = 0
        self.picked_assets: list[str] = []

        self.driver.click_handlers[self.asset_selector] = self._open_picker
        self.driver.click_handlers[self.up_selector] = lambda d, s: self._order_click("up")
        self.driver.click_handlers[self.down_selector] = lambda d, s: self._order_click("down")
        for symbol in ("EURUSD", "GBPUSD", "BTCUSD"):
            option = render_selector("trading.asset_option", symbol=symbol)
            self.driver.click_handlers[option] = lambda d, s, sym=symbol: self.picked_assets.append(sym)

    # -- runner factory ----------------------------------------------------

    def make_runner(self, **overrides) -> ActionRunner:
        params = dict(
            driver=self.driver,
            adapter=QuoteAdapter(),
            journal=self.journal,
            limits=self.limits,
            sleep=self.sleep,
            alert_sink=self.sink,
            entry_guard=self.entry_guard,
        )
        params.update(overrides)
        return ActionRunner(**params)

    # -- platform simulation ----------------------------------------------

    def sleep(self, seconds: float) -> None:
        self.clock.sleep(seconds)
        self._materialize_delayed()

    def _open_picker(self, driver: FakeDriver, selector: str) -> None:
        for symbol in ("EURUSD", "GBPUSD", "BTCUSD"):
            option = render_selector("trading.asset_option", symbol=symbol)
            driver.set_element(option, text=symbol)

    def _push_positions(self) -> None:
        self.driver.push_capture(POSITIONS_URL, {"positions": [dict(p) for p in self.positions]})

    def _order_click(self, direction: str) -> None:
        self.order_clicks += 1
        self.timeline.append(("order-click", None, None))
        if not self.land_orders:
            return
        amount = float(self.driver.element_value(self.amount_selector) or 0.0)
        picked = self.picked_assets[-1] if self.picked_assets else "EURUSD"
        symbol = picked[:3] + "/" + picked[3:] if "/" not in picked else picked
        position = {
            "id": f"sim-pos-{self._next_id}",
            "symbol": symbol,
            "direction": direction,
            "size": amount,
            "entry_price": 1.0865,
            "opened_at": "2026-12-23T12:00:00Z",
            "expiry_at": "2026-12-23T12:01:00Z",
            "pnl": 0.0,
        }
        self._next_id += 1
        if self.land_delay_s > 0:
            self.delayed.append({"at": self.clock.now() + self.land_delay_s, "position": position})
        else:
            self.positions.append(position)
            self._push_positions()

    def _materialize_delayed(self) -> None:
        due = [d for d in self.delayed if d["at"] <= self.clock.now()]
        for item in due:
            self.delayed.remove(item)
            self.positions.append(item["position"])
            self._push_positions()
        self._sync_close_buttons()

    def _sync_close_buttons(self) -> None:
        for p in self.positions:
            selector = render_selector("positions.close_button_by_id", position_id=p["id"])
            if self.driver.query(selector) is None:
                self.driver.set_element(selector, tag="button")
                self.driver.click_handlers[selector] = lambda d, s, pid=p["id"]: self._close_click(pid)
        open_ids = {p["id"] for p in self.positions}
        for element in list(self.driver.elements):
            if "data-position-id=" in element.selector and element.tag == "button":
                if not any(f"data-position-id='{i}'" in element.selector for i in open_ids):
                    self.driver.remove_element(element.selector)

    def _close_click(self, position_id: str) -> None:
        self.close_clicks += 1
        self.timeline.append(("close-click", position_id, None))
        if not self.close_lands:
            return
        self.positions = [p for p in self.positions if p["id"] != position_id]
        self._push_positions()
        self._sync_close_buttons()

    def add_position(self, position_id: str, *, symbol: str = "EUR/USD", direction: str = "up", size: float = 25.0) -> dict:
        position = {
            "id": position_id,
            "symbol": symbol,
            "direction": direction,
            "size": size,
            "entry_price": 1.0865,
            "opened_at": "2026-12-23T12:00:00Z",
            "pnl": 0.0,
        }
        self.positions.append(position)
        self._push_positions()
        self._sync_close_buttons()
        return position

    def enable_expiry(self, values=(30, 60, 120, 300)) -> str:
        selector = SELECTORS["trading.expiry_selector"].selector
        self.driver.set_element(selector, tag="button")
        self.driver.click_handlers[selector] = lambda d, s: [
            d.set_element(render_selector("trading.expiry_option", expiry_s=str(v)), tag="button")
            for v in values
        ]
        return selector

    def enable_sl_tp(self) -> tuple[str, str]:
        sl = SELECTORS["trading.stop_loss_input"].selector
        tp = SELECTORS["trading.take_profit_input"].selector
        self.driver.set_element(sl, tag="input", value="")
        self.driver.set_element(tp, tag="input", value="")
        return sl, tp


class ActionTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.h = Harness()
        self.runner = self.h.make_runner()


class TestAllowlist(unittest.TestCase):
    def test_exactly_four_flows(self) -> None:
        self.assertEqual(
            allowed_flows(), ("close_position", "place_order", "read_account", "read_quotes")
        )
        self.assertEqual(set(ALLOWED_FLOWS), set(allowed_flows()))
        self.assertEqual(set(FLOW_REGISTRY), set(ALLOWED_FLOWS))

    def test_unknown_flow_is_rejected(self) -> None:
        h = Harness()
        runner = h.make_runner()
        with self.assertRaises(FlowNotAllowedError) as ctx:
            runner.execute("delete_account")
        self.assertIn("not in the allowlist", str(ctx.exception))
        self.assertEqual(h.driver.click_calls, [])
        self.assertEqual(h.sink.of_kind(AlertKind.FLOW_REJECTED)[0].payload["flow"], "delete_account")

    def test_withdraw_transfer_deposit_flows_do_not_exist(self) -> None:
        h = Harness()
        runner = h.make_runner()
        for name in (
            "withdraw",
            "withdraw_funds",
            "withdrawal",
            "transfer",
            "transfer_funds",
            "deposit",
            "deposit_funds",
            "payout",
            "cashout",
        ):
            with self.assertRaises(FlowNotAllowedError, msg=name) as ctx:
                runner.execute(name, amount=10)
            self.assertIn("no withdrawal, transfer or deposit flow", str(ctx.exception))
        self.assertEqual(h.driver.click_calls, [])
        self.assertTrue(h.sink.of_kind(AlertKind.FLOW_REJECTED))
        self.assertEqual(len(h.journal.all_records()), 0)

    def test_module_has_no_forbidden_flow_functions(self) -> None:
        forbidden = ("withdraw", "withdrawal", "deposit", "transfer", "payout", "cashout")
        for name, member in vars(actions_module).items():
            if name.startswith("__"):
                continue
            if inspect.isfunction(member) or inspect.isclass(member):
                if getattr(member, "__module__", None) != actions_module.__name__:
                    continue
                for token in forbidden:
                    if token in name.lower() and name not in {"FORBIDDEN_FLOW_FRAGMENTS"}:
                        self.fail(f"unexpected forbidden symbol {name}")
        for name in FLOW_REGISTRY:
            for token in forbidden:
                self.assertNotIn(token, name)
        self.assertFalse(hasattr(ActionRunner, "withdraw"))
        self.assertFalse(hasattr(ActionRunner, "transfer"))
        self.assertFalse(hasattr(ActionRunner, "deposit"))

    def test_non_string_flow_rejected(self) -> None:
        h = Harness()
        runner = h.make_runner()
        with self.assertRaises(FlowNotAllowedError):
            runner.execute(123)  # type: ignore[arg-type]


class TestValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.limits = ActionLimits(min_amount=1.0, max_amount=100.0)

    def test_valid_place_order_args_are_normalized(self) -> None:
        args = validate_place_order_args(
            {"symbol": " eur/usd ", "direction": "up", "amount": 25, "expiry_s": 60, "stop_loss": 1.08},
            self.limits,
        )
        self.assertEqual(args["symbol"], "EUR/USD")
        self.assertEqual(args["direction"], "long")
        self.assertEqual(args["amount"], 25.0)
        self.assertEqual(args["expiry_s"], 60)
        self.assertEqual(args["stop_loss"], 1.08)
        self.assertIsNone(args["take_profit"])
        self.assertTrue(args["intent_id"].startswith("intent-"))

    def test_down_maps_to_short(self) -> None:
        args = validate_place_order_args({"symbol": "BTC/USD", "direction": "down", "amount": 10}, self.limits)
        self.assertEqual(args["direction"], "short")

    def test_invalid_place_order_args(self) -> None:
        base = {"symbol": "EUR/USD", "direction": "up", "amount": 10}
        bad_cases = [
            {**base, "amount": 0},
            {**base, "amount": -5},
            {**base, "amount": 100.01},
            {**base, "amount": 10.123},
            {**base, "amount": True},
            {**base, "amount": "25"},
            {**base, "amount": float("nan")},
            {**base, "amount": float("inf")},
            {**base, "symbol": "EUR/USD' OR '1'='1"},
            {**base, "symbol": ""},
            {**base, "direction": "sideways"},
            {**base, "direction": 1},
            {**base, "expiry_s": 45},
            {**base, "expiry_s": "60"},
            {**base, "expiry_s": True},
            {**base, "stop_loss": -1},
            {**base, "take_profit": 0},
            {**base, "bonus": "x"},
            {**base, "intent_id": "short"},
            {**base, "intent_id": "bad id with spaces"},
            {"direction": "up", "amount": 10},
        ]
        for case in bad_cases:
            with self.assertRaises(InvalidFlowArgsError, msg=repr(case)):
                validate_place_order_args(case, self.limits)

    def test_boundaries_are_accepted(self) -> None:
        lo = validate_place_order_args({"symbol": "EUR/USD", "direction": "up", "amount": 1}, self.limits)
        hi = validate_place_order_args({"symbol": "EUR/USD", "direction": "up", "amount": 100}, self.limits)
        self.assertEqual((lo["amount"], hi["amount"]), (1.0, 100.0))

    def test_hard_max_limit_is_enforced_regardless_of_caller(self) -> None:
        limits = ActionLimits(min_amount=1.0, max_amount=20.0)
        with self.assertRaises(InvalidFlowArgsError):
            validate_place_order_args({"symbol": "EUR/USD", "direction": "up", "amount": 21}, limits)

    def test_invalid_close_args(self) -> None:
        with self.assertRaises(InvalidFlowArgsError):
            validate_close_position_args({"position_id": "a' OR 'b"})
        with self.assertRaises(InvalidFlowArgsError):
            validate_close_position_args({"position_id": ""})
        with self.assertRaises(InvalidFlowArgsError):
            validate_close_position_args({"position_id": "p1", "amount": 5})
        ok = validate_close_position_args({"position_id": "demo-pos-0001"})
        self.assertEqual(ok["position_id"], "demo-pos-0001")

    def test_validate_read_quotes_args(self) -> None:
        self.assertEqual(validate_read_quotes_args({}), {"symbols": None})
        self.assertEqual(validate_read_quotes_args({"symbols": ["eurusd"]}), {"symbols": ["EURUSD"]})
        with self.assertRaises(InvalidFlowArgsError):
            validate_read_quotes_args({"symbols": "EURUSD"})
        with self.assertRaises(InvalidFlowArgsError):
            validate_read_quotes_args({"symbols": []})
        with self.assertRaises(InvalidFlowArgsError):
            validate_read_quotes_args({"symbols": ["bad symbol"]})
        with self.assertRaises(InvalidFlowArgsError):
            validate_read_quotes_args({"limit": 5})

    def test_limits_validation(self) -> None:
        with self.assertRaises(ValueError):
            ActionLimits(min_amount=0)
        with self.assertRaises(ValueError):
            ActionLimits(min_amount=10, max_amount=5)
        with self.assertRaises(ValueError):
            ActionLimits(verification_poll_s=0)
        with self.assertRaises(ValueError):
            ActionLimits(max_positions_per_symbol=0)

    def test_invalid_args_never_touch_the_browser(self) -> None:
        h = Harness()
        runner = h.make_runner()
        with self.assertRaises(InvalidFlowArgsError):
            runner.place_order(symbol="EUR/USD", direction="up", amount=500)
        self.assertEqual(h.driver.click_calls, [])
        self.assertEqual(h.driver.fill_calls, [])
        self.assertEqual(len(h.journal.all_records()), 0)


class TestPlaceOrder(ActionTestCase):
    def test_successful_place_order_is_verified_and_recorded_before_click(self) -> None:
        result = self.runner.place_order(
            symbol="EUR/USD", direction="up", amount=25, intent_id="intent-eurusd-up-0001"
        )
        self.assertTrue(result.ok)
        self.assertTrue(result.verified)
        self.assertFalse(result.duplicate)
        self.assertEqual(result.flow, "place_order")
        self.assertEqual(result.intent_id, "intent-eurusd-up-0001")
        self.assertEqual(result.data["position"]["symbol"], "EUR/USD")
        self.assertEqual(result.data["position"]["direction"], "long")
        self.assertEqual(result.data["position"]["size"], 25.0)
        self.assertEqual(result.data["evidence"], "network")

        # clicked asset picker -> option -> up button; amount filled
        self.assertEqual(self.h.picked_assets, [TRADING_SYMBOL])
        self.assertEqual(self.h.order_clicks, 1)
        self.assertEqual(
            self.h.driver.click_calls,
            [
                self.h.asset_selector,
                render_selector("trading.asset_option", symbol=TRADING_SYMBOL),
                self.h.up_selector,
            ],
        )
        self.assertEqual(self.h.driver.fill_calls, [(self.h.amount_selector, "25")])

        # intent was recorded BEFORE the order click
        record_index = self.h.timeline.index(
            ("journal-record", "intent-eurusd-up-0001", INTENT_RECORDED)
        )
        click_index = self.h.timeline.index(("order-click", None, None))
        self.assertLess(record_index, click_index)
        record = self.h.journal.get("intent-eurusd-up-0001")
        self.assertEqual(record.status, INTENT_VERIFIED)
        self.assertEqual(record.args["amount"], 25.0)

    def test_down_order_uses_down_button_and_short_direction(self) -> None:
        result = self.runner.execute(
            "place_order", symbol="BTC/USD", direction="down", amount=10, intent_id="intent-btc-down-0001"
        )
        self.assertTrue(result.verified)
        self.assertIn(self.h.down_selector, self.h.driver.click_calls)
        self.assertNotIn(self.h.up_selector, self.h.driver.click_calls)
        self.assertEqual(result.data["position"]["direction"], "short")

    def test_expiry_and_sl_tp_are_set_before_the_order_click(self) -> None:
        expiry_selector = self.h.enable_expiry()
        sl_selector, tp_selector = self.h.enable_sl_tp()
        result = self.runner.place_order(
            symbol="EUR/USD",
            direction="up",
            amount=25,
            expiry_s=60,
            stop_loss=1.08,
            take_profit=1.095,
            intent_id="intent-with-exits-0001",
        )
        self.assertTrue(result.verified)
        self.assertIn(expiry_selector, self.h.driver.click_calls)
        self.assertIn(
            render_selector("trading.expiry_option", expiry_s="60"), self.h.driver.click_calls
        )
        self.assertIn((sl_selector, "1.08"), self.h.driver.fill_calls)
        self.assertIn((tp_selector, "1.095"), self.h.driver.fill_calls)
        self.assertEqual(self.h.driver.click_calls[-1], self.h.up_selector)

    def test_missing_stop_loss_field_halts_before_order_click(self) -> None:
        with self.assertRaises(FlowStepError):
            self.runner.place_order(
                symbol="EUR/USD",
                direction="up",
                amount=25,
                stop_loss=1.08,
                intent_id="intent-missing-sl-0001",
            )
        self.assertEqual(self.h.order_clicks, 0)
        self.assertEqual(len(self.h.journal.all_records()), 0)

    def test_missing_asset_option_halts_before_order_click(self) -> None:
        self.h.driver.click_handlers[self.h.asset_selector] = lambda d, s: None
        with self.assertRaises(FlowStepError):
            self.runner.place_order(
                symbol="EUR/USD", direction="up", amount=25, intent_id="intent-no-asset-0001"
            )
        self.assertEqual(self.h.order_clicks, 0)
        self.assertEqual(len(self.h.journal.all_records()), 0)

    def test_selector_health_failure_halts_before_any_click(self) -> None:
        self.h.driver.remove_element(self.h.amount_selector)
        with self.assertRaises(SelectorHealthError) as ctx:
            self.runner.place_order(
                symbol="EUR/USD", direction="up", amount=25, intent_id="intent-unhealthy-0001"
            )
        self.assertIn("trading.amount_input", str(ctx.exception))
        self.assertEqual(self.h.driver.click_calls, [])
        self.assertEqual(self.h.driver.fill_calls, [])
        self.assertEqual(self.h.order_clicks, 0)
        self.assertEqual(len(self.h.journal.all_records()), 0)
        alerts = self.h.sink.of_kind(AlertKind.SELECTOR_HEALTH_FAILED)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].severity, "critical")
        self.assertEqual(alerts[0].payload["flow"], "place_order")

    def test_readback_timeout_marks_intent_unverified_and_alerts(self) -> None:
        self.h.land_orders = False
        with self.assertRaises(ExecutionVerificationError) as ctx:
            self.runner.place_order(
                symbol="EUR/USD", direction="up", amount=25, intent_id="intent-no-land-0001"
            )
        exc = ctx.exception
        self.assertEqual(exc.intent_id, "intent-no-land-0001")
        self.assertEqual(self.h.order_clicks, 1)
        record = self.h.journal.get("intent-no-land-0001")
        self.assertEqual(record.status, INTENT_UNVERIFIED)
        self.assertIn("no matching position", record.detail)
        alerts = self.h.sink.of_kind(AlertKind.EXECUTION_VERIFICATION_FAILED)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].payload["intent_id"], "intent-no-land-0001")
        self.assertEqual(alerts[0].severity, "critical")

    def test_retry_after_verified_is_a_duplicate_without_clicking(self) -> None:
        first = self.runner.place_order(
            symbol="EUR/USD", direction="up", amount=25, intent_id="intent-dup-0001"
        )
        second = self.runner.place_order(
            symbol="EUR/USD", direction="up", amount=25, intent_id="intent-dup-0001"
        )
        self.assertFalse(first.duplicate)
        self.assertTrue(second.duplicate)
        self.assertTrue(second.verified)
        self.assertEqual(second.data, first.data)
        self.assertEqual(self.h.order_clicks, 1)
        self.assertEqual(len(self.h.positions), 1)

    def test_intent_id_reuse_with_different_args_is_rejected(self) -> None:
        self.runner.place_order(symbol="EUR/USD", direction="up", amount=25, intent_id="intent-conflict-0001")
        with self.assertRaises(IntentConflictError):
            self.runner.place_order(
                symbol="EUR/USD", direction="up", amount=30, intent_id="intent-conflict-0001"
            )
        self.assertEqual(self.h.order_clicks, 1)
        self.assertEqual(len(self.h.positions), 1)

    def test_retry_after_timeout_finds_late_position_without_duplicate_click(self) -> None:
        self.h.land_delay_s = 1.5  # longer than verification timeout (1.0)
        with self.assertRaises(ExecutionVerificationError):
            self.runner.place_order(
                symbol="EUR/USD", direction="up", amount=25, intent_id="intent-late-0001"
            )
        self.assertEqual(self.h.order_clicks, 1)
        self.assertEqual(self.h.positions, [])
        self.assertEqual(self.h.journal.get("intent-late-0001").status, INTENT_UNVERIFIED)

        # the order lands while the worker was away; retry re-checks before clicking
        result = self.runner.place_order(
            symbol="EUR/USD", direction="up", amount=25, intent_id="intent-late-0001"
        )
        self.assertTrue(result.duplicate)
        self.assertTrue(result.verified)
        self.assertEqual(self.h.order_clicks, 1)
        self.assertEqual(len(self.h.positions), 1)
        self.assertEqual(self.h.journal.get("intent-late-0001").status, INTENT_VERIFIED)

    def test_retry_after_confirmed_absence_reclicks_once(self) -> None:
        self.h.land_orders = False
        with self.assertRaises(ExecutionVerificationError):
            self.runner.place_order(
                symbol="EUR/USD", direction="up", amount=25, intent_id="intent-reclick-0001"
            )
        self.assertEqual(self.h.order_clicks, 1)

        self.h.land_orders = True
        result = self.runner.place_order(
            symbol="EUR/USD", direction="up", amount=25, intent_id="intent-reclick-0001"
        )
        self.assertFalse(result.duplicate)
        self.assertTrue(result.verified)
        self.assertEqual(self.h.order_clicks, 2)
        self.assertEqual(len(self.h.positions), 1)  # exactly one order landed
        self.assertEqual(self.h.journal.get("intent-reclick-0001").status, INTENT_VERIFIED)

    def test_click_error_is_unverified_not_silent(self) -> None:
        # make the order button vanish right after the health pre-check
        original_open = self.h._open_picker

        def picker_then_remove(driver, selector):
            original_open(driver, selector)
            driver.remove_element(self.h.up_selector)

        self.h.driver.click_handlers[self.h.asset_selector] = picker_then_remove
        with self.assertRaises(ExecutionVerificationError):
            self.runner.place_order(
                symbol="EUR/USD", direction="up", amount=25, intent_id="intent-vanish-0001"
            )
        self.assertEqual(self.h.order_clicks, 0)
        self.assertEqual(self.h.journal.get("intent-vanish-0001").status, INTENT_UNVERIFIED)

    def test_conflict_guard_blocks_second_position_on_same_symbol(self) -> None:
        self.runner.place_order(
            symbol="EUR/USD", direction="up", amount=25, intent_id="intent-first-0001"
        )
        with self.assertRaises(ActionBlockedError) as ctx:
            self.runner.place_order(
                symbol="EUR/USD", direction="down", amount=10, intent_id="intent-second-0001"
            )
        self.assertIn("conflict guard", str(ctx.exception))
        self.assertEqual(self.h.order_clicks, 1)
        self.assertEqual(len(self.h.positions), 1)

    def test_conflict_guard_allows_other_symbol(self) -> None:
        self.runner.place_order(
            symbol="EUR/USD", direction="up", amount=25, intent_id="intent-eur-0001"
        )
        result = self.runner.place_order(
            symbol="GBP/USD", direction="up", amount=25, intent_id="intent-gbp-0001"
        )
        self.assertTrue(result.verified)
        self.assertEqual(self.h.order_clicks, 2)

    def test_max_open_positions_limit(self) -> None:
        h = Harness(limits=ActionLimits(max_open_positions=1, verification_timeout_s=1.0, verification_poll_s=0.25))
        runner = h.make_runner()
        runner.place_order(symbol="EUR/USD", direction="up", amount=25, intent_id="intent-max-0001")
        with self.assertRaises(ActionBlockedError):
            runner.place_order(symbol="GBP/USD", direction="up", amount=25, intent_id="intent-max-0002")
        self.assertEqual(h.order_clicks, 1)

    def test_entry_guard_blocks_before_any_click(self) -> None:
        def guard() -> None:
            raise EntriesHaltedError(ConnectionState.HALTED, "simulated halt")

        h = Harness(entry_guard=guard)
        runner = h.make_runner()
        with self.assertRaises(ActionBlockedError):
            runner.place_order(symbol="EUR/USD", direction="up", amount=25, intent_id="intent-guard-0001")
        self.assertEqual(h.driver.click_calls, [])
        self.assertEqual(len(h.journal.all_records()), 0)
        self.assertEqual(len(h.sink.of_kind(AlertKind.ENTRY_BLOCKED)), 1)

    def test_watchdog_guard_integration_halts_and_recovers(self) -> None:
        clock = FakeClock(start=1_000.0)
        driver = FakeDriver(clock=clock)
        driver.launch("/tmp/browser-profile")
        for name in DEFAULT_HEALTHCHECK_NAMES:
            driver.set_element(SELECTORS[name].selector)
        sink = CollectingAlertSink()
        watchdog = ConnectionWatchdog(clock=clock.now, alert_sink=sink)
        watchdog.evaluate(alive=driver.health_check().alive)

        h = Harness()
        h.driver = driver
        h.clock = clock
        h.sink = sink
        h.runner = None
        runner = ActionRunner(
            driver,
            journal=InMemoryIntentJournal(),
            limits=ActionLimits(verification_timeout_s=1.0, verification_poll_s=0.25),
            sleep=h.sleep,
            alert_sink=sink,
            entry_guard=watchdog.require_entries_allowed,
        )
        # connect H's handlers to this driver
        h.driver.click_handlers[h.asset_selector] = h._open_picker
        h.driver.click_handlers[h.up_selector] = lambda d, s: h._order_click("up")
        clock.sleep = h.sleep  # type: ignore[method-assign]

        watchdog.mark_disconnected("browser crashed", open_positions=[])
        with self.assertRaises(ActionBlockedError):
            runner.place_order(symbol="EUR/USD", direction="up", amount=25, intent_id="intent-halted-0001")
        self.assertEqual(h.order_clicks, 0)
        self.assertEqual(sink.of_kind(AlertKind.BROWSER_DISCONNECTED)[0].payload["new_entries_halted"], True)

        watchdog.record_heartbeat()
        result = runner.place_order(
            symbol="EUR/USD", direction="up", amount=25, intent_id="intent-recovered-0001"
        )
        self.assertTrue(result.verified)
        self.assertEqual(h.order_clicks, 1)


class TestClosePosition(unittest.TestCase):
    def setUp(self) -> None:
        self.h = Harness()
        self.runner = self.h.make_runner()
        self.h.add_position("pos-1")

    def _close_selector(self, position_id: str = "pos-1") -> str:
        return render_selector("positions.close_button_by_id", position_id=position_id)

    def test_close_position_verified(self) -> None:
        result = self.runner.close_position(position_id="pos-1", intent_id="intent-close-0001")
        self.assertTrue(result.ok)
        self.assertTrue(result.verified)
        self.assertFalse(result.duplicate)
        self.assertEqual(result.data, {"position_id": "pos-1", "closed": True})
        self.assertEqual(self.h.close_clicks, 1)
        self.assertIn(self._close_selector(), self.h.driver.click_calls)
        record = self.h.journal.get("intent-close-0001")
        self.assertEqual(record.status, INTENT_VERIFIED)
        self.assertEqual(record.args, {"position_id": "pos-1"})
        # intent recorded before the close click
        record_index = self.h.timeline.index(("journal-record", "intent-close-0001", INTENT_RECORDED))
        click_index = self.h.timeline.index(("close-click", "pos-1", None))
        self.assertLess(record_index, click_index)

    def test_close_position_timeout_alerts_and_marks_unverified(self) -> None:
        self.h.close_lands = False
        with self.assertRaises(ExecutionVerificationError) as ctx:
            self.runner.close_position(position_id="pos-1", intent_id="intent-close-fail-0001")
        self.assertEqual(ctx.exception.intent_id, "intent-close-fail-0001")
        self.assertEqual(self.h.journal.get("intent-close-fail-0001").status, INTENT_UNVERIFIED)
        alerts = self.h.sink.of_kind(AlertKind.EXECUTION_VERIFICATION_FAILED)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].payload["position_id"], "pos-1")
        self.assertEqual(self.h.close_clicks, 1)

    def test_close_retry_after_verified_does_not_click_again(self) -> None:
        self.runner.close_position(position_id="pos-1", intent_id="intent-close-dup-0001")
        second = self.runner.close_position(position_id="pos-1", intent_id="intent-close-dup-0001")
        self.assertTrue(second.duplicate)
        self.assertTrue(second.verified)
        self.assertEqual(self.h.close_clicks, 1)

    def test_close_retry_after_unresolved_finds_closed_position_without_click(self) -> None:
        self.h.close_lands = False
        with self.assertRaises(ExecutionVerificationError):
            self.runner.close_position(position_id="pos-1", intent_id="intent-close-late-0001")
        # the close lands late (platform-side)
        self.h.positions = []
        self.h._push_positions()
        self.h._sync_close_buttons()
        result = self.runner.close_position(position_id="pos-1", intent_id="intent-close-late-0001")
        self.assertTrue(result.duplicate)
        self.assertTrue(result.verified)
        self.assertEqual(self.h.close_clicks, 1)

    def test_close_missing_button_while_position_open_is_step_error(self) -> None:
        self.h.driver.remove_element(self._close_selector())
        with self.assertRaises(FlowStepError):
            self.runner.close_position(position_id="pos-1", intent_id="intent-close-missing1")
        self.assertEqual(self.h.close_clicks, 0)
        self.assertEqual(len(self.h.journal.all_records()), 0)

    def test_close_unknown_position_is_step_error(self) -> None:
        with self.assertRaises(FlowStepError) as ctx:
            self.runner.close_position(position_id="pos-unknown", intent_id="intent-close-unknown1")
        self.assertIn("not open", str(ctx.exception))
        self.assertEqual(self.h.close_clicks, 0)

    def test_close_health_precheck_failure_halts(self) -> None:
        self.h.driver.remove_element(SELECTORS["positions.panel"].selector)
        with self.assertRaises(SelectorHealthError):
            self.runner.close_position(position_id="pos-1", intent_id="intent-close-unhealthy")
        self.assertEqual(self.h.close_clicks, 0)
        self.assertEqual(len(self.h.journal.all_records()), 0)

    def test_close_conflict_intent_rejected(self) -> None:
        self.h.add_position("pos-2")
        self.runner.close_position(position_id="pos-1", intent_id="intent-close-conflict")
        with self.assertRaises(IntentConflictError):
            self.runner.close_position(position_id="pos-2", intent_id="intent-close-conflict")


class TestReadFlows(unittest.TestCase):
    def setUp(self) -> None:
        self.h = Harness()
        self.runner = self.h.make_runner()

    def test_read_account_from_captures(self) -> None:
        self.h.driver.push_capture(ACCOUNT_URL, fixture("account.json"))
        self.h.driver.push_capture(POSITIONS_URL, fixture("positions.json"))
        result = self.runner.read_account()
        self.assertTrue(result.ok)
        self.assertIsNone(result.intent_id)
        self.assertEqual(result.data["balance"]["total"], 10000.0)
        self.assertEqual(len(result.data["positions"]), 2)
        self.assertEqual(result.data["positions"][0]["symbol"], "EUR/USD")

    def test_read_account_from_dom_fallback(self) -> None:
        self.h.driver.set_element(SELECTORS["account.balance"].selector, text="$9,750.00")
        self.h.driver.set_element(SELECTORS["positions.empty_state"].selector)
        result = self.runner.read_account()
        self.assertEqual(result.data["balance"]["total"], 9750.0)
        self.assertEqual(result.data["balance"]["source"], "dom")
        self.assertEqual(result.data["positions"], [])

    def test_read_account_without_data_raises_data_read_error(self) -> None:
        self.h.driver.remove_element(SELECTORS["account.balance"].selector)
        self.h.driver.set_element(SELECTORS["account.balance"].selector, text="")
        with self.assertRaises(DataReadError):
            self.runner.read_account()

    def test_read_account_health_precheck(self) -> None:
        self.h.driver.remove_element(SELECTORS["account.balance"].selector)
        with self.assertRaises(SelectorHealthError):
            self.runner.read_account()

    def test_read_quotes_from_captures_with_symbol_filter(self) -> None:
        self.h.driver.push_capture(QUOTES_URL, fixture("quotes_rest.json"))
        result = self.runner.read_quotes()
        self.assertEqual(set(result.data["quotes"]), {"EURUSD", "GBPUSD", "BTCUSD"})
        filtered = self.runner.read_quotes(symbols=["eurusd"])
        self.assertEqual(set(filtered.data["quotes"]), {"EURUSD"})
        self.assertEqual(filtered.data["quotes"]["EURUSD"]["bid"], 1.08642)

    def test_read_quotes_dom_fallback(self) -> None:
        self.h.driver.set_element(
            SELECTORS["quotes.row"].selector,
            attributes={"data-symbol": "EUR/USD", "data-bid": "1.0864", "data-ask": "1.0866"},
        )
        result = self.runner.read_quotes()
        self.assertEqual(result.data["quotes"]["EURUSD"]["source"], "dom")

    def test_read_quotes_empty_raises(self) -> None:
        with self.assertRaises(DataReadError):
            self.runner.read_quotes()

    def test_read_quotes_health_precheck(self) -> None:
        self.h.driver.remove_element(SELECTORS["quotes.watchlist"].selector)
        with self.assertRaises(SelectorHealthError):
            self.runner.read_quotes()

    def test_read_account_rejects_unexpected_arguments(self) -> None:
        with self.assertRaises(InvalidFlowArgsError):
            self.runner.execute("read_account", limit=5)

    def test_read_flows_write_no_intent_and_click_nothing(self) -> None:
        self.h.driver.push_capture(ACCOUNT_URL, fixture("account.json"))
        self.h.driver.push_capture(POSITIONS_URL, fixture("positions_flat.json"))
        self.h.driver.push_capture(QUOTES_URL, fixture("quotes_rest.json"))
        self.runner.read_account()
        self.runner.read_quotes()
        self.assertEqual(self.h.driver.click_calls, [])
        self.assertEqual(self.h.driver.fill_calls, [])
        self.assertEqual(self.h.journal.all_records(), [])


class TestFileIntentJournal(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "journal" / "intents.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_record_update_and_reload(self) -> None:
        journal = FileIntentJournal(self.path)
        journal.record(
            IntentRecord("intent-file-0001", "place_order", {"symbol": "EUR/USD"}, INTENT_RECORDED, 1.0, 1.0)
        )
        journal.update("intent-file-0001", status=INTENT_VERIFIED, at=2.0, detail="ok", result={"x": 1})
        reloaded = FileIntentJournal(self.path)
        record = reloaded.get("intent-file-0001")
        self.assertEqual(record.status, INTENT_VERIFIED)
        self.assertEqual(record.detail, "ok")
        self.assertEqual(record.result, {"x": 1})
        self.assertEqual(record.created_at, 1.0)

    def test_duplicate_record_and_unknown_update_rejected(self) -> None:
        journal = FileIntentJournal(self.path)
        record = IntentRecord("intent-file-0002", "place_order", {}, INTENT_RECORDED, 1.0, 1.0)
        journal.record(record)
        with self.assertRaises(IntentJournalError):
            journal.record(record)
        with self.assertRaises(IntentJournalError):
            journal.update("missing-intent", status=INTENT_VERIFIED, at=1.0)

    def test_corrupt_journal_raises(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("{not-json}\n")
        with self.assertRaises(IntentJournalError):
            FileIntentJournal(self.path)

    def test_verified_intent_survives_runner_restart(self) -> None:
        journal = FileIntentJournal(self.path)
        h = Harness(journal=journal)
        runner = h.make_runner(journal=journal)
        first = runner.place_order(
            symbol="EUR/USD", direction="up", amount=25, intent_id="intent-restart-0001"
        )
        self.assertTrue(first.verified)

        restarted_journal = FileIntentJournal(self.path)
        runner2 = h.make_runner(journal=restarted_journal)
        second = runner2.place_order(
            symbol="EUR/USD", direction="up", amount=25, intent_id="intent-restart-0001"
        )
        self.assertTrue(second.duplicate)
        self.assertEqual(h.order_clicks, 1)


class TestInMemoryJournal(unittest.TestCase):
    def test_record_update_and_history(self) -> None:
        journal = InMemoryIntentJournal()
        self.assertIsNone(journal.get("x"))
        journal.record(IntentRecord("intent-mem-0001", "place_order", {"a": 1}, INTENT_RECORDED, 1.0, 1.0))
        journal.update("intent-mem-0001", status=INTENT_UNVERIFIED, at=2.0, detail="missed")
        self.assertEqual(journal.get("intent-mem-0001").status, INTENT_UNVERIFIED)
        self.assertEqual(len(journal.history), 2)
        self.assertEqual(len(journal.all_records()), 1)
        with self.assertRaises(IntentJournalError):
            journal.record(IntentRecord("intent-mem-0001", "place_order", {}, INTENT_RECORDED, 1.0, 1.0))
        with self.assertRaises(IntentJournalError):
            journal.update("nope", status=INTENT_VERIFIED, at=1.0)


if __name__ == "__main__":
    unittest.main()
