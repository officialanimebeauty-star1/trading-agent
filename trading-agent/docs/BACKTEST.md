# Backtester, metrics and walk-forward validation (Phase 3)

Package: `src/olamyad_agent/backtest/`. Pure Python, no network, no database.
Every number reported comes from the trade log and equity series of the run
that produced it; nothing here is a profitability claim.

| Module | Contents |
|---|---|
| `costs.py` | `CostModel`: maker/taker fees, spread, slippage, gap-aware fill prices |
| `models.py` | `BacktestConfig`, `TrailingStop`, `TradeRecord`, `ExitFill`, `EquityPoint`, `EntryRejection`, `FilterBlockRecord`, `BacktestResult` |
| `engine.py` | `Backtester` / `run_backtest`: event-driven signal → risk gate → order path |
| `metrics.py` | pure metric functions + `PerformanceReport` + `summarize` |
| `walkforward.py` | `ParameterGrid`, `WalkForwardConfig`, `run_walk_forward`, `WalkForwardReport` |
| `sample.py` | runnable sample backtest on the Phase 2 fixture |

## Event path (same as live would use)

For each bar `i` in `[start_index, end_index)`:

1. **Pending fill at bar open.** A candidate emitted at bar `i−1`'s close is
   attempted at bar `i`'s open:
   - skipped and logged as `missed_entry_zone` if the open is outside
     `[entry_low, entry_high]`;
   - otherwise the market fill is `open × (1 ± (half_spread + slippage))`, the
     **existing `RiskEngine`** is called with
     `OrderRequest(entry=fill_price, stop=signal stop, take_profit=TP1)` and the
     account state tracked by the engine (equity, day-start equity, peak
     equity, open positions, trades today, consecutive losses, last loss time,
     `now = bar.ts`). A rejection is logged with its `RejectionCode`s and its
     message; the signal is not re-tried.
   - approved size = `RiskDecision.quantity` (equity × risk% / stop distance,
     floored to the lot step); the taker entry fee is charged immediately.
2. **Manage the open position on the bar** (including the entry bar):
   - MAE/MFE updated from the bar's low/high;
   - **stop first, conservatively**: if the bar's range reaches the stop, the
     whole remaining position exits at the stop and no take-profit counts for
     that bar;
   - otherwise take-profits are filled in order TP1 → TP2 → TP3 while the
     bar's high (long) / low (short) reaches each level, closing
     `allocations[k] × initial quantity` (the last one closes the remainder);
   - stop moves: `breakeven_after_tp1` moves the stop to the entry price once
     TP1 fills; `TrailingStop(activate_after_tp, atr_mult, atr_period)` trails
     the stop at each bar close to `atr_mult × ATR(entry bar)` behind the bar's
     favorable extreme once the activation target has filled. Moved stops are
     checked from the **next** bar;
   - a closed trade updates consecutive losses and the last-loss time.
3. **End of data** (last bar, `close_at_end=True`): any open position is closed
   at the bar close with market costs, reason `end_of_data`.
4. **Mark to market** at the bar close: `equity = balance + remaining × (close − entry) × sign`,
   peak equity updated, one `EquityPoint` appended.
5. **Decision at the bar close** when flat (and before the final bar): the
   strategy evaluates bars `0..i`; a candidate is queued for the next bar's
   open and logged; a setup blocked by a hard filter is logged as a
   `FilterBlockRecord` with the filter reasons.

Only one position is open at a time per run (matching the default
`max_positions_per_symbol = 1`), so consecutive-loss cooldown, max open
positions and per-day trade limits behave as they would for a single-symbol
account. Decisions are never taken from future bars (see the lookahead tests).

## Costs and fills (`CostModel`)

All strategy levels are mid-market prices. Defaults: taker 5 bps, maker 2 bps,
spread 2 bps (1 bps per side), slippage 1 bp.

| Fill | Price | Fee |
|---|---|---|
| Market entry (long) | `mid × (1 + half_spread + slippage)` | taker |
| Market entry (short) | `mid × (1 − half_spread − slippage)` | taker |
| Stop exit (long) | `min(stop, open) × (1 − half_spread − slippage)` | taker |
| Stop exit (short) | `max(stop, open) × (1 + half_spread + slippage)` | taker |
| TP limit (long) | `max(level, open × (1 − half_spread))` | maker |
| TP limit (short) | `min(level, open × (1 + half_spread))` | maker |
| End of data | `close × (1 ∓ (half_spread + slippage))` | taker |

Gaps through a stop fill at the open (worse than the stop); gaps through a
target fill at the open adjusted by the half spread (never worse than the
limit). Fees are charged on notional at each fill.

## Trade log

`TradeRecord` per closed round trip: entry/exit times and bar indices, entry
fill price, initial and final stop, TP1–3, planned RR, quantity, risk per unit,
risk amount, notional, every `ExitFill` (reason `tp1|tp2|tp3|stop|breakeven_stop|trailing_stop|end_of_data`,
quantity, price, gross PnL, fee), entry/exit/total fees, gross PnL, net PnL,
R multiple (`net PnL / (quantity × |entry − initial stop|)`), MAE/MFE in price
and in R (positive magnitudes: worst adverse and best favorable excursion from
entry across the bars held), bars held, exit reason and the signal rationale.

`BacktestResult` also holds `candidates`, `rejections` (risk / missed zone),
`filter_blocks`, the per-bar `equity_curve` and `bars_in_market`;
`performance(periods_per_year)` returns a `PerformanceReport`;
`to_dict()` is JSON-serialisable.

## Metrics (`metrics.py`)

Pure functions over `TradeRecord`s and/or an equity series:

| Function | Definition |
|---|---|
| `net_pnl` | sum of net trade PnL |
| `gross_profit`, `gross_loss` | sums of positive / absolute negative net trade results |
| `win_rate` | wins ÷ trades (win = net PnL > 0) |
| `average_win`, `average_loss`, `payoff_ratio` | mean win ÷ mean loss (magnitudes) |
| `expectancy`, `expectancy_r` | mean net PnL per trade; mean R multiple per trade |
| `profit_factor` | gross profit ÷ gross loss (`inf` with no losses, `None` with no trades) |
| `avg_planned_rr` | mean TP1/stop RR at signal time |
| `sharpe_ratio` | mean / sample std of per-bar returns × √`periods_per_year` (risk-free is annual) |
| `sortino_ratio` | mean excess ÷ target semi-deviation × √`periods_per_year` |
| `max_drawdown` → `DrawdownStats` | max peak-to-trough %, absolute drop, peak/trough/recovery indices, duration in bars |
| `max_drawdown_duration` | longest run of bars strictly below the running peak |
| `exposure` | bars in market ÷ total bars |
| `deflated_sharpe_ratio` | Bailey & López de Prado DSR for `trials` configurations (probability) |
| `summarize` | all of the above in a `PerformanceReport` |

`periods_per_year` is a parameter everywhere; the walk-forward defaults to
`365 × 24 × 3600 / timeframe.seconds` (24/7 market).

## Walk-forward (`walkforward.py`)

```
    [---- train window ----)[-- test window --)
        [---- train window ----)[-- test window --)     step = test_bars by default
```

- `make_folds(n, config)`: train `[s, s+train_bars)`, test `[s+train_bars, s+train_bars+test_bars)`,
  `s` advancing by `step_bars`. Test windows may not overlap
  (`step_bars ≥ test_bars` enforced) so out-of-sample trades are never counted twice.
- `warmup_bars` history before each window start is prepended as *history
  only*: `start_index` is passed to the backtester so no decision or trade is
  taken before the window's first bar, but indicators are warm.
- **Train only**: every grid combination is backtested on the train window;
  the combination with the best `selection_metric` (`net_pnl` default;
  `expectancy_r`, `profit_factor`, `win_rate`, `return_pct` available) among
  those with at least `min_train_trades` trades is chosen. Ties keep grid
  order. If nothing meets the trade floor the fold is flagged
  `eligible=False, fallback_used=True` and the best raw score is taken.
- **Test**: the chosen parameters are run once on the unseen test window.
- **Out-of-sample aggregate**: test trades from all folds are concatenated and
  the test equity curves are chained (each scaled to start from the running
  out-of-sample equity). The report carries the same metrics on that aggregate.
- **Parameter sensitivity grid**: every grid combination is also run on each
  fold's test window (reported per fold, summarised across folds). For the
  chosen combination the report lists its immediate grid neighbours (one step
  in one dimension) and `neighbor_positive_ratio`: the share of neighbour
  combinations whose test net PnL is positive. A low ratio is the signature of
  a parameter set that only works at one grid point.
- **Multiple-testing note**: `grid_size × folds` train evaluations, out-of-sample
  trade count, deflated Sharpe ratio of the out-of-sample returns with
  `trials = grid_size`, and a plain-language note. With `grid_size = 1` the
  deflation reference is zero; with several folds and configurations the DSR
  falls quickly toward 0 unless the out-of-sample Sharpe is genuinely strong.
  No claim is made from a train score, and a fold with no trades reports
  `None` metrics rather than zero-filled ones.

`WalkForwardReport.to_dict()` is JSON-serialisable (trade and equity detail
optional via `include_trades` / `include_equity`).

## Running a sample backtest

From `trading-agent/` (offline, Python 3.11+ with numpy optional):

```bash
PYTHONPATH=src python3 -m olamyad_agent.backtest.sample          # text summary
PYTHONPATH=src python3 -m olamyad_agent.backtest.sample --json   # full JSON
PYTHONPATH=src python3 -m olamyad_agent.backtest.sample --fixture tests/fixtures/phase2_candles_1h.json
```

It loads the Phase 2 260-bar ETH/USDT 1h fixture, runs each strategy once over
the whole fixture with default parameters, then a small walk-forward (train 120
/ test 60 / warm-up 60, 4-point grid each; `trend_pullback`'s sample grid sets
`ema_trend=None` because 260 bars cannot warm up an EMA-200) and prints
candidate/trade counts, net PnL, win rate, max drawdown and the
multiple-testing note.

Programmatic use:

```python
from olamyad_agent.backtest import BacktestConfig, run_backtest
from olamyad_agent.strategies import BreakoutVolumeStrategy

result = run_backtest(candles, BreakoutVolumeStrategy(), BacktestConfig(symbol="ETH/USDT"))
print(result.summary())
```

## Tests that pin the behaviour

- `tests/test_backtest_engine.py` — hand-derived single-trade PnL with fees,
  spread and slippage; stop-first ordering; gap-through fills; partial
  TP1/TP2/TP3; breakeven and trailing stops; risk-gate and entry-zone
  rejections; daily trade cap; short-side accounting; lookahead invariance.
- `tests/test_backtest_metrics.py` — hand-computed metrics, drawdown and
  duration series, DSR monotonicity, JSON-safe report.
- `tests/test_walkforward.py` — fold boundaries, grid, smoke test on the
  fixture, independent recomputation of the train-only selection, test-window
  perturbation does not change that fold's choice, sensitivity neighbours,
  multiple-testing section.
- `tests/test_backtest_filters.py` — hard filters inside the backtest path
  (news blackout window edges, conflicting/correlated exposure, stale and
  future quotes).
