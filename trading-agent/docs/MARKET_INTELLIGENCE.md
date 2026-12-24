# Market intelligence and feature layer (Phase 2)

Pure-Python implementation of ARCHITECTURE.md Part B (indicators, structure,
regime, feature snapshots) plus the hard strategy filters from the Olymptrade
audit. No network, no external services, no order placement.

Package: `src/olamyad_agent/market/`

| Module | Contents |
|---|---|
| `indicators.py` | causal SMA/EMA, RSI, MACD, ATR, Bollinger Bands, Stochastic RSI, volume SMA |
| `structure.py` | swing highs/lows, trend, S/R clusters, supply/demand zones, candlestick patterns, regime |
| `features.py` | one JSON-serializable feature vector per bar, DB snapshots, reproduction check |
| `filters.py` | news blackout, conflicting/correlated exposure, arbitrage/quote-latency filters |

## Indicator conventions

Every series is aligned with the input bars: index `i` uses bars `0..i` only and
is `None` during warmup. numpy is used for rolling windows/differences when
installed; a pure-Python path gives identical results (`set_pure_python(True)` in
tests).

- **SMA(n)** arithmetic mean of the last n values; first value at index n-1.
- **EMA(n)** seeded with SMA of the first n values, then `alpha = 2/(n+1)`.
- **RSI(n)** Wilder smoothing; first value at index n (cannot exceed latest bar).
  Zero average loss -> 100 (50 when average gain is also zero).
- **MACD(fast, slow, signal)** EMA(fast)-EMA(slow); signal is an EMA of the MACD
  line seeded with its first `signal` values; histogram = line - signal.
- **ATR(n)** Wilder smoothing over true range; TR[0] = high-low, first ATR at
  index n averages TR[1..n].
- **Bollinger(n, k)** SMA(n) +/- k * population std (ddof=0); width = band / mid.
- **Stochastic RSI** raw stoch of RSI over `stoch_period` readings (flat range ->
  50), %K = SMA(raw, k), %D = SMA(%K, d).
- **volume_sma(n)** SMA of volume.

## Structure rules

- **Swings**: fractal high/low strictly above/below the `left` bars before and
  `right` bars after; equal extremes do not qualify. Each swing records
  `confirmed_index = index + right`; `confirmed_swings` hides unconfirmed ones.
- **Trend**: last two confirmed swing highs and lows. Higher highs + higher lows
  = `up`; lower highs + lower lows = `down`; mixed or insufficient = `ranging`.
- **S/R clusters**: greedy clustering of swing prices within `tolerance_pct`
  percent of the cluster mean; levels below/above latest close are support /
  resistance.
- **Supply/demand zones**: a confirmed swing low (high) followed within
  `impulse_bars` by a close more than `impulse_atr_mult * ATR` above the swing
  bar's high (below its low). Zone spans the swing bar's low/high and body edge;
  `confirmed_index = max(impulse bar, swing confirmation bar)`.
- **Candlestick patterns** (documented list only): bullish/bearish engulfing,
  hammer, shooting star, doji (body <= 10% of range), bullish/bearish pin bar
  (wick >= 60% and body <= 25% of range), inside bar. Hammer/shooting star:
  dominant wick >= 2x body, opposite wick <= body, body <= 50% of range.
- **Regime**: mid-rank percentile of current ATR among the last `lookback` ATR
  readings (ties count half, so flat ATR sits near 50). At or above
  `high_volatility_percentile` (default 80) -> `high_volatility`; otherwise the
  trend maps to `trending_up` / `trending_down` / `ranging`.

## Feature snapshots

`build_feature_snapshot(venue, symbol, timeframe, candles, index)` returns a
`FeatureSnapshot` with:

- flat `values` dict (price/returns, MA set, momentum, volatility, volume,
  structure, zones, pattern flags, regime), floats rounded to 6 decimals and
  never NaN/inf;
- `inputs` containing the feature set version (`v1`), the full `FeatureConfig`,
  the bar timestamp, and every OHLCV bar up to `index` used in the calculation.

Only bars up to `index` are passed to indicator/structure code, so appending
future bars never changes a stored snapshot. `store_feature_snapshot` upserts
into the existing `features` table keyed by
(venue, symbol, timeframe, ts, feature_set_version); `verify_snapshot` recomputes
the vector from stored inputs and checks exact equality.

## Hard strategy filters

`evaluate_hard_filters(intent, ...)` is pure and collects every reason:

1. `news_blackout`: blocks entries in the configured window before/after
   high-impact events (symbol/currency aware).
2. `conflicting_exposure`: blocks opposite-side exposure on the same symbol or on
   symbols whose absolute correlation >= `max_correlation`.
3. `arbitrage_strategy_filter`, `quote_freshness`, `cross_venue_arbitrage`: reject
   non-directional strategies, stale/future quotes, and quote pairs whose locked
   profit after fees exceeds the configured threshold.

## Tests

`tests/test_market_indicators.py`, `test_market_structure.py`,
`test_market_features.py`, `test_market_filters.py` and `test_market_golden.py`
(113 tests) cover hand-checked indicator values, numpy/pure equivalence, golden
files, no-lookahead checks, snapshot JSON/DB reproducibility and every filter.
Fixtures:
- `tests/fixtures/phase2_candles_1h.json` (260 fixed ETH/USDT 1h bars)
- `tests/fixtures/golden_phase2_features.json`
- `tests/fixtures/golden_phase2_indicators.json`
- `tests/fixtures/golden_phase2_structure.json`
