"""Runnable sample backtest on the Phase 2 fixture (offline, no network).

Usage (from the ``trading-agent`` directory):

    PYTHONPATH=src python3 -m olamyad_agent.backtest.sample
    PYTHONPATH=src python3 -m olamyad_agent.backtest.sample --json
    PYTHONPATH=src python3 -m olamyad_agent.backtest.sample --fixture path/to/candles.json

For every strategy it runs one backtest over the whole fixture with the
strategy's default parameters and then a small walk-forward (grid on train,
evaluate on test). The fixture has only 260 hourly bars, so the default
trend-pullback parameters (EMA-200 warm-up) cannot trade on it; the sample
walk-forward uses shorter settings for that strategy. Nothing here is a
profitability claim: it is a smoke run of the Phase 3 code paths.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from ..data.normalization import normalize_rows
from ..data.schemas import Candle, Timeframe
from ..strategies import STRATEGY_REGISTRY, get_strategy
from .engine import run_backtest
from .models import BacktestConfig
from .walkforward import ParameterGrid, WalkForwardConfig, run_walk_forward

DEFAULT_FIXTURE = "tests/fixtures/phase2_candles_1h.json"

SAMPLE_GRIDS: dict[str, dict[str, list[Any]]] = {
    "trend_pullback": {"ema_trend": [None], "ema_fast": [8, 13], "ema_slow": [21, 34]},
    "range_fade": {"touch_atr": [0.1, 0.3], "rsi_long_max": [40.0, 50.0]},
    "breakout_volume": {"breakout_lookback": [10, 20], "volume_mult": [1.2, 1.5]},
}


def _resolve_fixture(path: str | None) -> Path:
    if path:
        return Path(path)
    candidate = Path(DEFAULT_FIXTURE)
    if candidate.exists():
        return candidate
    root = Path(__file__).resolve().parents[3]
    fallback = root / DEFAULT_FIXTURE
    return fallback


def load_fixture_candles(path: str | None = None) -> tuple[list[Candle], str, Timeframe]:
    fixture = _resolve_fixture(path)
    data = json.loads(fixture.read_text())
    candles = normalize_rows(data["rows"])
    symbol = str(data.get("symbol", "ETH/USDT"))
    timeframe = Timeframe.parse(str(data.get("timeframe", "1h")))
    return candles, symbol, timeframe


def run_sample(
    candles: Sequence[Candle],
    symbol: str,
    timeframe: Timeframe,
    *,
    fixture_label: str = DEFAULT_FIXTURE,
) -> dict[str, Any]:
    output: dict[str, Any] = {
        "fixture": fixture_label,
        "symbol": symbol,
        "timeframe": timeframe.value,
        "bars": len(candles),
        "note": "smoke run of Phase 3 code paths; not a profitability claim",
        "strategies": {},
    }
    for strategy_id in STRATEGY_REGISTRY:
        strategy = get_strategy(strategy_id)
        config = BacktestConfig(symbol=symbol, timeframe=timeframe)
        result = run_backtest(candles, strategy, config)
        grid_space = SAMPLE_GRIDS.get(strategy_id)
        wf_summary: dict[str, Any] | None = None
        if grid_space:
            wf_config = WalkForwardConfig(
                train_bars=120,
                test_bars=60,
                warmup_bars=60,
                selection_metric="net_pnl",
                min_train_trades=1,
                backtest=config,
            )
            report = run_walk_forward(candles, strategy, ParameterGrid(grid_space), wf_config)
            wf_summary = {
                "grid_size": report.grid_size,
                "folds": len(report.folds),
                "chosen": [f.chosen_label for f in report.folds],
                "oos_metrics": report.oos_metrics,
                "multiple_testing": report.multiple_testing,
                "sensitivity_summary": report.sensitivity_summary,
            }
        output["strategies"][strategy_id] = {
            "version": strategy.version,
            "full_run": result.summary(),
            "walk_forward": wf_summary,
        }
    return output


def _print_summary(output: dict[str, Any]) -> None:
    print(f"fixture: {output['fixture']} ({output['symbol']} {output['timeframe']}, {output['bars']} bars)")
    for strategy_id, block in output["strategies"].items():
        perf = block["full_run"]["performance"]
        print(f"\n{strategy_id} v{block['version']} — full fixture, default params")
        print(
            f"  candidates={block['full_run']['candidates']} trades={perf['trade_count']} "
            f"net_pnl={perf['net_pnl']:.2f} win_rate={perf['win_rate']} "
            f"max_dd_pct={perf['max_drawdown_pct']:.2f} "
            f"final_equity={perf['final_equity']:.2f}"
        )
        wf = block.get("walk_forward")
        if wf:
            oos = wf["oos_metrics"]
            print(
                f"  walk-forward: grid={wf['grid_size']} folds={wf['folds']} "
                f"chosen={wf['chosen']}"
            )
            print(
                f"  out-of-sample: trades={oos['trade_count']} net_pnl={oos['net_pnl']:.2f} "
                f"win_rate={oos['win_rate']} max_dd_pct={oos['max_drawdown_pct']:.2f}"
            )
            print(f"  multiple-testing: {wf['multiple_testing']['note']}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sample Phase 3 backtest on the Phase 2 fixture")
    parser.add_argument("--fixture", default=None, help=f"candle JSON fixture (default: {DEFAULT_FIXTURE})")
    parser.add_argument("--json", action="store_true", help="print the full report as JSON")
    args = parser.parse_args(argv)
    candles, symbol, timeframe = load_fixture_candles(args.fixture)
    output = run_sample(candles, symbol, timeframe, fixture_label=str(_resolve_fixture(args.fixture)))
    if args.json:
        print(json.dumps(output, indent=2, default=str))
    else:
        _print_summary(output)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
