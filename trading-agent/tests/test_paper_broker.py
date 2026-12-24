from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from olamyad_agent.backtest.costs import CostModel
from olamyad_agent.data.schemas import Candle
from olamyad_agent.db.models import OrderSide, OrderStatus, PositionStatus
from olamyad_agent.execution.broker import (
    BrokerOrderRequest,
    InvalidOrderError,
    OrderNotFoundError,
    PaperBroker,
    TrailingSpec,
    UnknownSymbolError,
)

T0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)


def bar(h=100.0, l=100.0, o=None, c=None, ts=T0):
    o = h if o is None else o
    c = l if c is None else c
    return Candle(ts=ts, open=o, high=h, low=l, close=c, volume=100.0)


class TestPaperBrokerValidation(unittest.TestCase):
    def test_rejects_unknown_symbol(self) -> None:
        broker = PaperBroker(["BTC/USDT"])
        broker.set_price("BTC/USDT", 100.0, T0)
        with self.assertRaises(UnknownSymbolError):
            broker.submit_order(BrokerOrderRequest(symbol="ETH/USDT", side="buy", quantity=1))
        with self.assertRaises(UnknownSymbolError):
            broker.on_candle("ETH/USDT", bar())

    def test_rejects_invalid_order_requests(self) -> None:
        with self.assertRaises(InvalidOrderError):
            BrokerOrderRequest(symbol="BTC/USDT", side="buy", quantity=0)
        with self.assertRaises(InvalidOrderError):
            BrokerOrderRequest(symbol="BTC/USDT", side="buy", quantity=1, order_type="limit")
        with self.assertRaises(InvalidOrderError):
            BrokerOrderRequest(
                symbol="BTC/USDT", side="buy", quantity=1, take_profit_2=110.0
            )
        with self.assertRaises(InvalidOrderError):
            BrokerOrderRequest(symbol="BTC/USDT", side="buy", quantity=1, allocations=(0.5, 0.4, 0.4))

    def test_rejects_stop_and_target_on_wrong_side(self) -> None:
        broker = PaperBroker(["BTC/USDT"])
        broker.set_price("BTC/USDT", 100.0, T0)
        with self.assertRaises(InvalidOrderError):
            broker.submit_order(
                BrokerOrderRequest(symbol="BTC/USDT", side="buy", quantity=1, stop_loss=101.0)
            )
        with self.assertRaises(InvalidOrderError):
            broker.submit_order(
                BrokerOrderRequest(symbol="BTC/USDT", side="buy", quantity=1, take_profit=99.0)
            )
        with self.assertRaises(InvalidOrderError):
            broker.submit_order(
                BrokerOrderRequest(
                    symbol="BTC/USDT", side="buy", quantity=1, take_profit=105.0, take_profit_2=104.0
                )
            )
        with self.assertRaises(InvalidOrderError):
            broker.submit_order(
                BrokerOrderRequest(symbol="BTC/USDT", side="sell", quantity=1, stop_loss=99.0)
            )

    def test_rejects_market_order_without_price(self) -> None:
        broker = PaperBroker(["BTC/USDT"])
        with self.assertRaises(InvalidOrderError):
            broker.submit_order(BrokerOrderRequest(symbol="BTC/USDT", side="buy", quantity=1))

    def test_unknown_order_lookup(self) -> None:
        broker = PaperBroker(["BTC/USDT"])
        with self.assertRaises(OrderNotFoundError):
            broker.get_order("missing")
        with self.assertRaises(OrderNotFoundError):
            broker.cancel_order("missing")

    def test_deterministic_ids(self) -> None:
        def run():
            broker = PaperBroker(["BTC/USDT"])
            broker.set_price("BTC/USDT", 100.0, T0)
            order = broker.submit_order(
                BrokerOrderRequest(symbol="BTC/USDT", side="buy", quantity=1, stop_loss=90, take_profit=105)
            )
            broker.on_candle("BTC/USDT", bar(h=106, l=99, o=100, c=105))
            return order, broker

        order_a, broker_a = run()
        order_b, broker_b = run()
        self.assertEqual(order_a.broker_order_id, order_b.broker_order_id)
        self.assertEqual(order_a.broker_order_id, "paper-ord-000001")
        self.assertEqual(order_a.fills[0].fill_id, order_b.fills[0].fill_id)
        self.assertEqual(order_a.position_id, "paper-pos-000001")
        self.assertEqual(
            [p.position_id for p in broker_a.get_positions(open_only=False)],
            [p.position_id for p in broker_b.get_positions(open_only=False)],
        )


class TestPaperBrokerFills(unittest.TestCase):
    def setUp(self) -> None:
        self.broker = PaperBroker(["BTC/USDT"], initial_balance=10_000.0, costs=CostModel())
        self.broker.set_price("BTC/USDT", 100.0, T0)

    def test_market_long_entry_exact_numbers(self) -> None:
        order = self.broker.submit_order(
            BrokerOrderRequest(symbol="BTC/USDT", side=OrderSide.BUY, quantity=1.0, stop_loss=98.0, take_profit=105.0)
        )
        self.assertEqual(order.status, OrderStatus.FILLED)
        self.assertEqual(order.broker_order_id, "paper-ord-000001")
        self.assertAlmostEqual(order.avg_fill_price, 100.02)
        self.assertAlmostEqual(order.fee, 0.05001)
        self.assertEqual(len(order.fills), 1)
        self.assertEqual(order.fills[0].reason, "entry")

        positions = self.broker.get_positions()
        self.assertEqual(len(positions), 1)
        pos = positions[0]
        self.assertAlmostEqual(pos.entry_price, 100.02)
        self.assertEqual(pos.remaining, 1.0)
        self.assertEqual(pos.status, PositionStatus.OPEN)
        self.assertAlmostEqual(pos.entry_fee, 0.05001)
        self.assertAlmostEqual(pos.realized_pnl, -0.05001)

        balance = self.broker.get_balance()
        self.assertAlmostEqual(balance.balance, 10_000.0 - 0.05001)
        # mark at mid 100: entry was 100.02, so unrealized is -0.02
        self.assertAlmostEqual(balance.equity, 10_000.0 - 0.05001 - 0.02)
        self.assertAlmostEqual(balance.fees_paid, 0.05001)
        self.assertEqual(balance.open_positions, 1)

    def test_market_short_entry_and_stop_exact_numbers(self) -> None:
        order = self.broker.submit_order(
            BrokerOrderRequest(symbol="BTC/USDT", side="sell", quantity=1.0, stop_loss=102.0, take_profit=95.0)
        )
        self.assertAlmostEqual(order.avg_fill_price, 99.98)
        self.assertAlmostEqual(order.fee, 0.04999)
        # bar opens 101, gaps nowhere, high 103 hits stop 102
        self.broker.on_candle("BTC/USDT", bar(o=101.0, h=103.0, l=100.5, c=102.5))
        pos = self.broker.get_positions(open_only=False)[0]
        self.assertEqual(pos.status, PositionStatus.CLOSED)
        self.assertEqual(pos.close_reason, "stop")
        self.assertAlmostEqual(pos.exit_price, 102.0204)
        expected = (99.98 - 102.0204) - 0.04999 - (102.0204 * 0.0005)
        self.assertAlmostEqual(pos.realized_pnl, expected)
        self.assertAlmostEqual(pos.realized_pnl, -2.1414002)

    def test_long_stop_exact_numbers(self) -> None:
        self.broker.submit_order(
            BrokerOrderRequest(symbol="BTC/USDT", side="buy", quantity=1.0, stop_loss=98.0, take_profit=105.0)
        )
        self.broker.on_candle("BTC/USDT", bar(o=99.0, h=100.0, l=97.0, c=98.5))
        pos = self.broker.get_positions(open_only=False)[0]
        self.assertEqual(pos.status, PositionStatus.CLOSED)
        self.assertEqual(pos.close_reason, "stop")
        self.assertAlmostEqual(pos.exit_price, 97.9804)
        # gross -2.0396, entry fee 0.05001, exit fee 97.9804 * 0.0005
        self.assertAlmostEqual(pos.realized_pnl, -2.1386002)
        balance = self.broker.get_balance()
        self.assertAlmostEqual(balance.balance, 10_000.0 - 2.1386002)
        self.assertAlmostEqual(balance.equity, balance.balance)
        self.assertEqual(balance.open_positions, 0)

    def test_gap_through_stop_fills_at_open(self) -> None:
        self.broker.submit_order(
            BrokerOrderRequest(symbol="BTC/USDT", side="buy", quantity=1.0, stop_loss=98.0, take_profit=105.0)
        )
        self.broker.on_candle("BTC/USDT", bar(o=95.0, h=96.0, l=94.0, c=95.0))
        pos = self.broker.get_positions(open_only=False)[0]
        self.assertAlmostEqual(pos.exit_price, 94.981)
        self.assertAlmostEqual(pos.realized_pnl, -5.1365005)

    def test_stop_first_rule_ignores_targets_in_same_bar(self) -> None:
        self.broker.submit_order(
            BrokerOrderRequest(symbol="BTC/USDT", side="buy", quantity=1.0, stop_loss=98.0, take_profit=105.0)
        )
        # bar range contains both stop 98 and TP 105
        self.broker.on_candle("BTC/USDT", bar(o=99.0, h=106.0, l=97.0, c=105.0))
        pos = self.broker.get_positions(open_only=False)[0]
        self.assertEqual(pos.status, PositionStatus.CLOSED)
        self.assertEqual(pos.close_reason, "stop")
        self.assertEqual(pos.tp_filled, 0)
        self.assertEqual([f.reason for f in pos.fills], ["stop"])
        self.assertAlmostEqual(pos.realized_pnl, -2.1386002)

    def test_partial_tp1_tp2_tp3_exact_numbers(self) -> None:
        order = self.broker.submit_order(
            BrokerOrderRequest(
                symbol="BTC/USDT",
                side="buy",
                quantity=1.0,
                stop_loss=90.0,
                take_profit=105.0,
                take_profit_2=110.0,
                take_profit_3=115.0,
                allocations=(0.4, 0.3, 0.3),
            )
        )
        self.assertEqual(order.status, OrderStatus.FILLED)

        fills1 = self.broker.on_candle("BTC/USDT", bar(o=101.0, h=106.0, l=99.0, c=105.0))
        self.assertEqual([(f.reason, round(f.quantity, 10), f.maker) for f in fills1], [("tp1", 0.4, True)])
        self.assertAlmostEqual(fills1[0].price, 105.0)
        self.assertAlmostEqual(fills1[0].fee, 0.0084)
        pos = self.broker.get_positions()[0]
        self.assertEqual(pos.status, PositionStatus.OPEN)
        self.assertAlmostEqual(pos.remaining, 0.6)
        self.assertEqual(pos.tp_filled, 1)

        fills2 = self.broker.on_candle("BTC/USDT", bar(o=105.0, h=111.0, l=104.0, c=110.0, ts=T0 + timedelta(hours=1)))
        self.assertEqual([f.reason for f in fills2], ["tp2"])
        self.assertAlmostEqual(fills2[0].quantity, 0.3)
        self.assertAlmostEqual(fills2[0].price, 110.0)
        self.assertAlmostEqual(fills2[0].fee, 0.0066)
        pos = self.broker.get_positions()[0]
        self.assertAlmostEqual(pos.remaining, 0.3)

        fills3 = self.broker.on_candle("BTC/USDT", bar(o=110.0, h=116.0, l=109.0, c=115.0, ts=T0 + timedelta(hours=2)))
        self.assertEqual([f.reason for f in fills3], ["tp3"])
        self.assertAlmostEqual(fills3[0].quantity, 0.3)
        self.assertAlmostEqual(fills3[0].price, 115.0)
        self.assertAlmostEqual(fills3[0].fee, 0.0069)
        pos = self.broker.get_positions(open_only=False)[0]
        self.assertEqual(pos.status, PositionStatus.CLOSED)
        self.assertEqual(pos.close_reason, "tp3")
        self.assertAlmostEqual(pos.exit_price, 109.5)
        self.assertAlmostEqual(pos.realized_pnl, 9.40809)
        self.assertAlmostEqual(pos.exit_fees, 0.0219)
        balance = self.broker.get_balance()
        self.assertAlmostEqual(balance.balance, 10_000.0 + 9.40809)
        self.assertAlmostEqual(balance.fees_paid, 0.05001 + 0.0219)

    def test_single_tp_closes_whole_remaining_position(self) -> None:
        self.broker.submit_order(
            BrokerOrderRequest(symbol="BTC/USDT", side="buy", quantity=2.0, stop_loss=90.0, take_profit=105.0)
        )
        fills = self.broker.on_candle("BTC/USDT", bar(o=100.0, h=106.0, l=99.0, c=105.0))
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0].reason, "tp1")
        self.assertAlmostEqual(fills[0].quantity, 2.0)
        pos = self.broker.get_positions(open_only=False)[0]
        self.assertEqual(pos.status, PositionStatus.CLOSED)
        self.assertEqual(pos.close_reason, "tp1")

    def test_trailing_stop_moves_after_tp1_and_fills_next_bar(self) -> None:
        self.broker.submit_order(
            BrokerOrderRequest(
                symbol="BTC/USDT",
                side="buy",
                quantity=1.0,
                stop_loss=90.0,
                take_profit=105.0,
                take_profit_2=110.0,
                take_profit_3=115.0,
                trailing=TrailingSpec(activate_after_tp=1, atr_mult=2.0, atr_at_entry=1.0),
            )
        )
        self.broker.on_candle("BTC/USDT", bar(o=100.0, h=106.0, l=99.0, c=105.0))
        pos = self.broker.get_positions()[0]
        self.assertTrue(pos.trailing_active)
        self.assertAlmostEqual(pos.stop_loss, 104.0)
        self.assertEqual(pos.stop_label, "trailing_stop")

        fills = self.broker.on_candle("BTC/USDT", bar(o=105.0, h=105.0, l=103.0, c=103.5, ts=T0 + timedelta(hours=1)))
        self.assertEqual([f.reason for f in fills], ["trailing_stop"])
        self.assertAlmostEqual(fills[0].price, 103.9792)
        pos = self.broker.get_positions(open_only=False)[0]
        self.assertEqual(pos.status, PositionStatus.CLOSED)
        # tp1 1.992 + trail 2.37552 gross; fees 0.05001 + 0.0084 + 0.03119376
        self.assertAlmostEqual(pos.realized_pnl, 4.27791624)

    def test_breakeven_after_tp1(self) -> None:
        self.broker.submit_order(
            BrokerOrderRequest(
                symbol="BTC/USDT",
                side="buy",
                quantity=1.0,
                stop_loss=90.0,
                take_profit=105.0,
                take_profit_2=110.0,
                take_profit_3=115.0,
                breakeven_after_tp1=True,
            )
        )
        self.broker.on_candle("BTC/USDT", bar(o=100.0, h=106.0, l=99.0, c=105.0))
        pos = self.broker.get_positions()[0]
        self.assertAlmostEqual(pos.stop_loss, 100.02)
        self.assertEqual(pos.stop_label, "breakeven_stop")
        fills = self.broker.on_candle("BTC/USDT", bar(o=100.5, h=101.0, l=99.0, c=100.0, ts=T0 + timedelta(hours=1)))
        self.assertEqual([f.reason for f in fills], ["breakeven_stop"])
        pos = self.broker.get_positions(open_only=False)[0]
        self.assertEqual(pos.status, PositionStatus.CLOSED)

    def test_limit_order_rests_then_fills_and_can_be_cancelled(self) -> None:
        order = self.broker.submit_order(
            BrokerOrderRequest(
                symbol="BTC/USDT",
                side="buy",
                quantity=1.0,
                order_type="limit",
                limit_price=95.0,
                stop_loss=90.0,
                take_profit=110.0,
            )
        )
        self.assertEqual(order.status, OrderStatus.SUBMITTED)
        self.assertEqual(self.broker.get_positions(), [])
        fills = self.broker.on_candle("BTC/USDT", bar(o=96.0, h=97.0, l=94.0, c=95.5))
        self.assertEqual(len(fills), 1)
        self.assertAlmostEqual(fills[0].price, 95.0)
        self.assertTrue(fills[0].maker)
        self.assertEqual(self.broker.get_order(order.broker_order_id).status, OrderStatus.FILLED)

        pending = self.broker.submit_order(
            BrokerOrderRequest(
                symbol="BTC/USDT", side="buy", quantity=1.0, order_type="limit", limit_price=50.0
            )
        )
        cancelled = self.broker.cancel_order(pending.broker_order_id)
        self.assertEqual(cancelled.status, OrderStatus.CANCELLED)

    def test_manual_close_and_on_price_tick(self) -> None:
        self.broker.submit_order(
            BrokerOrderRequest(symbol="BTC/USDT", side="buy", quantity=1.0, stop_loss=90.0, take_profit=120.0)
        )
        pos = self.broker.get_positions()[0]
        closed = self.broker.close_position(pos.position_id, ts=T0 + timedelta(minutes=5), price=102.0, reason="manual_close")
        self.assertEqual(closed.status, PositionStatus.CLOSED)
        self.assertEqual(closed.close_reason, "manual_close")
        self.assertAlmostEqual(closed.exit_price, 102.0 * 0.9998)

        self.broker.set_price("BTC/USDT", 100.0, T0)
        self.broker.submit_order(
            BrokerOrderRequest(symbol="BTC/USDT", side="buy", quantity=1.0, stop_loss=98.0, take_profit=105.0)
        )
        fills = self.broker.on_price("BTC/USDT", 97.0, T0 + timedelta(minutes=1))
        self.assertEqual([f.reason for f in fills], ["stop"])

    def test_duplicate_client_order_id_is_idempotent(self) -> None:
        req = BrokerOrderRequest(
            symbol="BTC/USDT", side="buy", quantity=1.0, stop_loss=90.0, take_profit=105.0, client_order_id="sig-1-entry"
        )
        first = self.broker.submit_order(req)
        second = self.broker.submit_order(req)
        self.assertEqual(first.broker_order_id, second.broker_order_id)
        self.assertEqual(len(self.broker.get_positions()), 1)


if __name__ == "__main__":
    unittest.main()
