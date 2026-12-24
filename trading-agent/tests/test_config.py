from __future__ import annotations

import json
import logging
import os
import unittest
from unittest import mock

from olamyad_agent.config import Settings, TradingMode, get_settings
from olamyad_agent.logging_config import JsonFormatter, setup_logging
from olamyad_agent.risk.models import RiskLimits


class TestSettings(unittest.TestCase):
    def test_defaults(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            settings = Settings(_env_file=None)
        self.assertEqual(settings.mode, TradingMode.SIGNAL)  # safe default: signals only
        self.assertEqual(settings.risk, RiskLimits())
        self.assertEqual(settings.risk.risk_per_trade_pct, 0.5)
        self.assertEqual(settings.risk.max_daily_loss_pct, 3.0)
        self.assertEqual(settings.risk.max_drawdown_pct, 10.0)
        self.assertFalse(settings.is_production)

    def test_env_override_and_nested_risk(self) -> None:
        env = {
            "DATABASE_URL": "postgresql+psycopg://u:p@db:5432/x",
            "REDIS_URL": "redis://r:6379/1",
            "MODE": "analysis_only",
            "APP_ENV": "production",
            "LOG_LEVEL": "DEBUG",
            "LOG_JSON": "true",
            "RISK__RISK_PER_TRADE_PCT": "0.75",
            "RISK__MAX_OPEN_POSITIONS": "2",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            settings = Settings(_env_file=None)
        self.assertEqual(settings.database_url, "postgresql+psycopg://u:p@db:5432/x")
        self.assertEqual(settings.redis_url, "redis://r:6379/1")
        self.assertEqual(settings.mode, TradingMode.ANALYSIS_ONLY)
        self.assertEqual(settings.risk.risk_per_trade_pct, 0.75)
        self.assertEqual(settings.risk.max_open_positions, 2)
        self.assertTrue(settings.log_json)
        self.assertTrue(settings.is_production)

    def test_mode_values(self) -> None:
        self.assertEqual({m.value for m in TradingMode}, {"analysis_only", "signal", "autonomous"})

    def test_invalid_mode_rejected(self) -> None:
        with mock.patch.dict(os.environ, {"MODE": "yolo"}, clear=True):
            with self.assertRaises(Exception):
                Settings(_env_file=None)

    def test_risk_limits_validation(self) -> None:
        with self.assertRaises(Exception):
            RiskLimits(risk_per_trade_pct=0)
        with self.assertRaises(Exception):
            RiskLimits(risk_per_trade_pct=10)
        with self.assertRaises(Exception):
            RiskLimits(max_open_positions=0)

    def test_get_settings_overrides(self) -> None:
        settings = get_settings(mode="autonomous")
        self.assertEqual(settings.mode, TradingMode.AUTONOMOUS)


class TestLogging(unittest.TestCase):
    def test_json_formatter_emits_valid_json_with_extras(self) -> None:
        record = logging.LogRecord(
            "olamyad_agent.test", logging.INFO, __file__, 1, "hello %s", ("world",), None
        )
        record.symbol = "BTC/USDT"
        output = json.loads(JsonFormatter().format(record))
        self.assertEqual(output["message"], "hello world")
        self.assertEqual(output["symbol"], "BTC/USDT")
        self.assertEqual(output["level"], "INFO")

    def test_setup_logging_installs_one_handler(self) -> None:
        logger = setup_logging("WARNING", json_output=True, force=True)
        root = logging.getLogger()
        self.assertEqual(len(root.handlers), 1)
        self.assertEqual(root.level, logging.WARNING)
        self.assertEqual(logger.name, "olamyad_agent")


if __name__ == "__main__":
    unittest.main()
