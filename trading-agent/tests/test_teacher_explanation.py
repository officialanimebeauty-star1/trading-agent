from __future__ import annotations

import unittest
from datetime import timedelta

from olamyad_agent.market.filters import FilterReason, FilterResult
from olamyad_agent.signals.order_intent import OrderIntentDecision
from olamyad_agent.strategies.models import StrategyDecision
from olamyad_agent.teacher import (
    FakeLLMClient,
    collect_stored_numbers,
    explain_rejection,
    explain_signal,
    sanitize_narrative,
)
from olamyad_agent.teacher.provider import DEFAULT_SYSTEM_PROMPT
from tests.backtest_helpers import T0, make_candles, make_snapshot, make_structure
from tests.backtest_helpers import ScriptedStrategy
from tests.signal_helpers import persist_signal
from tests.support import make_session, make_sqlite_engine

SIGNAL = {
    "id": 7,
    "symbol": "BTC/USDT",
    "timeframe": "1h",
    "direction": "long",
    "status": "active",
    "entry_zone_low": 99.0,
    "entry_zone_high": 101.0,
    "stop_loss": 98.5,
    "tp1": 105.0,
    "tp2": 110.0,
    "tp3": 115.0,
    "rr": 2.0,
    "confidence": None,
    "confidence_sample_size": 5,
    "invalidation": 98.5,
    "expires_at": "2026-12-01T02:00:00+00:00",
    "created_at": "2026-12-01T01:00:00+00:00",
    "strategy_version": 1000000,
    "rationale": {
        "strategy_id": "trend_pullback",
        "regime": "trending_up",
        "conditions": {"ema_stack_bullish": True, "rsi_below_50": True},
        "values": {"rsi_14": 42.5, "atr_14": 1.25},
        "confidence": {
            "status": "insufficient_data",
            "insufficient_data": True,
            "sample_size": 5,
            "min_sample": 20,
        },
    },
}


class TestSignalExplanation(unittest.TestCase):
    def test_templated_explanation_without_llm_uses_only_stored_fields(self) -> None:
        result = explain_signal(SIGNAL)
        self.assertFalse(result.llm_used)
        self.assertIsNone(result.narrative)
        self.assertEqual(result.signal_id, 7)
        joined = "\n".join(result.fact_lines)
        self.assertIn("BTC/USDT", joined)
        self.assertIn("Strategy: trend_pullback", joined)
        self.assertIn("Stop loss: 98.5", joined)
        self.assertIn("TP1 105", joined)
        self.assertIn("Planned reward-to-risk (TP1 vs stop): 2", joined)
        self.assertIn("trending_up", joined)
        self.assertIn("rsi_14: 42.5", joined)
        self.assertIn("Confidence: insufficient data (sample size 5, minimum 20)", joined)
        self.assertIn("not investment advice", result.text)
        self.assertEqual(result.disclaimer, result.text.splitlines()[-1])

    def test_prompt_contains_only_stored_fields(self) -> None:
        fake = FakeLLMClient(replies=["The stop loss is 98.5 below the entry zone."])
        result = explain_signal(SIGNAL, llm=fake)
        self.assertTrue(result.llm_used)
        self.assertEqual(len(fake.requests), 1)
        request = fake.requests[0]
        self.assertEqual(request.system, DEFAULT_SYSTEM_PROMPT)
        self.assertEqual(request.prompt, result.prompt)
        self.assertIn('"symbol": "BTC/USDT"', request.prompt)
        self.assertIn('"stop_loss": 98.5', request.prompt)
        self.assertIn('"rsi_14": 42.5', request.prompt)
        self.assertIn("trend_pullback", request.prompt)
        # prompt is the JSON of the whitelisted facts only
        self.assertNotIn("invented", request.prompt.lower())
        self.assertEqual(result.narrative, "The stop loss is 98.5 below the entry zone.")
        self.assertIn("The stop loss is 98.5", result.text)
        self.assertIn("Explanation:", result.text)

    def test_model_cannot_add_numbers_not_in_stored_record(self) -> None:
        fake = FakeLLMClient(
            replies=[
                "The stop is 98.5 and the target is 105, "
                "so a win rate of 87% and profit of 9999 are expected."
            ]
        )
        result = explain_signal(SIGNAL, llm=fake)
        self.assertNotIn("9999", result.text)
        self.assertNotIn("87%", result.text)
        self.assertIn("[unverified number]", result.text)
        self.assertEqual(set(result.unverified_numbers_removed), {"87%", "9999"})
        self.assertTrue(any("removed number(s)" in w for w in result.warnings))
        # stored numbers that the model echoed are kept
        self.assertIn("98.5", result.narrative or "")
        self.assertIn("105", result.narrative or "")

    def test_allowed_numbers_handle_decimals_percent_and_commas(self) -> None:
        allowed = collect_stored_numbers({"equity": 10000.0, "ratio": 0.25})
        cleaned, removed = sanitize_narrative(
            "Equity of 10,000 with a 25% ratio and 0.25 share; invented 31.", allowed
        )
        self.assertEqual(removed, ["31"])
        self.assertNotIn("31", cleaned)
        self.assertIn("10,000", cleaned)
        self.assertIn("25%", cleaned)

    def test_signal_without_rationale_says_so(self) -> None:
        signal = {"symbol": "ETH/USDT", "direction": "short", "stop_loss": 2000.0}
        result = explain_signal(signal)
        self.assertIn("No structured rationale was recorded", result.text)
        self.assertIn("Stop loss: 2000", result.text)
        self.assertIn("insufficient data", result.text.lower())

    def test_orm_signal_row_can_be_explained(self) -> None:
        engine = make_sqlite_engine()
        session = make_session(engine)
        try:
            row = persist_signal(
                session,
                direction="long",
                symbol="BTC/USDT",
                entry_price=100.0,
                stop_loss=98.0,
                tp1=105.0,
                rationale={
                    "strategy_id": "trend_pullback",
                    "regime": "trending_up",
                    "conditions": {"scripted": True},
                    "values": {"close": 100.0},
                },
            )
            session.commit()
            result = explain_signal(row)
            self.assertEqual(result.signal_id, int(row.id))
            self.assertIn("BTC/USDT", result.text)
            self.assertIn("Direction: long", result.text)
            self.assertIn("Stop loss: 98", result.text)
            self.assertIn("scripted", result.text)
        finally:
            session.close()
            engine.dispose()

    def test_invalid_signal_raises(self) -> None:
        with self.assertRaises(ValueError):
            explain_signal({"unrelated": 1})
        with self.assertRaises(ValueError):
            explain_signal(None)


class TestRejectionExplanation(unittest.TestCase):
    def test_rejection_from_mapping_and_number_guard(self) -> None:
        rejection = {
            "symbol": "BTC/USDT",
            "strategy_id": "trend_pullback",
            "setup_found": True,
            "reasons": ["filter:news_blackout"],
            "message": "high-impact event within window",
        }
        fake = FakeLLMClient(replies=["Blocked by news blackout; wait 42 minutes."])
        result = explain_rejection(rejection, llm=fake)
        self.assertTrue(result.llm_used)
        self.assertIn("filter:news_blackout", result.text)
        self.assertIn("high-impact event within window", result.text)
        self.assertNotIn("42", result.text)
        self.assertEqual(result.unverified_numbers_removed, ("42",))
        self.assertIn("[unverified number]", result.text)
        self.assertIn("not investment advice", result.text)
        self.assertIn("news_blackout", fake.requests[0].prompt)

    def test_rejection_from_order_intent_decision(self) -> None:
        decision = OrderIntentDecision(
            approved=False,
            signal_id=3,
            idempotency_key="signal-3-entry",
            rejection_codes=("rr_below_min",),
            primary_code="rr_below_min",
            symbol="BTC/USDT",
            direction="long",
            side="buy",
            rr=1.1,
            entry_price=100.0,
            stop_loss=98.0,
        )
        result = explain_rejection(decision)
        self.assertIn("rr_below_min", result.text)
        self.assertIn("Primary reason: rr_below_min", result.text)
        self.assertIn("Planned reward-to-risk: 1.1", result.text)
        self.assertIn("direction long", result.text)

    def test_rejection_from_no_setup_decision(self) -> None:
        candles = make_candles([(100.0, 101.0, 99.0, 100.0)] * 3)
        snapshot = make_snapshot(2, T0 + timedelta(hours=3), {}, make_structure(2))
        decision = ScriptedStrategy([]).evaluate(candles, snapshot)
        self.assertIsNone(decision.candidate)
        result = explain_rejection(decision)
        self.assertIn("no_setup", result.text)
        self.assertIn("Setup conditions met: no", result.text)

    def test_rejection_from_filter_block(self) -> None:
        filter_result = FilterResult.blocked(FilterReason.NEWS_BLACKOUT, "event in 5 minutes")
        decision = StrategyDecision(
            strategy_id="trend_pullback",
            strategy_version="1.0.0",
            index=1,
            decision_time=T0,
            candidate=None,
            reasons=("filter:news_blackout", "event in 5 minutes"),
            filter_result=filter_result,
            setup_found=True,
        )
        result = explain_rejection(decision)
        self.assertIn("filter:news_blackout", result.text)
        self.assertIn("Hard filter block(s): news_blackout", result.text)
        self.assertIn("Setup conditions met: yes", result.text)

    def test_rejection_invalid_input(self) -> None:
        with self.assertRaises(ValueError):
            explain_rejection({})
        with self.assertRaises(ValueError):
            explain_rejection(None)


if __name__ == "__main__":
    unittest.main()
