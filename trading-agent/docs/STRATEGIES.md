# Strategies (Phase 3)

Package: `src/olamyad_agent/strategies/`. Three transparent rule strategies, each
versioned, parameterised, documented here and testable in isolation. No ML, no
prompts, no discretionary step: a strategy either finds a complete setup whose
every rule holds on closed bars, or returns **no setup** with the broken
conditions named.

| Module | Contents |
|---|---|
| `context.py` | `MarketSeries`: causal indicator series + structure per bar, `MarketSnapshot` / `FeatureView`, `StructureSnapshot` |
| `models.py` | `SignalCandidate`, `StrategyDecision`, `FilterContext` |
| `base.py` | `Strategy` protocol, `StrategyParams`, `Setup`, TP placement, hard-filter gate |
| `trend_pullback.py` | `TrendPullbackStrategy` (`trend_pullback` v1.0.0) |
| `range_fade.py` | `RangeFadeStrategy` (`range_fade` v1.0.0) |
| `breakout.py` | `BreakoutVolumeStrategy` (`breakout_volume` v1.0.0) |

## Common contract

### Inputs

A strategy's `evaluate(candles, snapshot, filters)` reads only:

- `candles` — the closed bar series; `snapshot.index` is the last closed bar;
- `snapshot.features` — a causal, lazily computed feature snapshot for that bar
  with the same key names as `market/features.py` (`ema_{p}`, `rsi_{p}`,
  `atr_{p}`, `volume_sma_{p}`, `volume_ratio_{p}`, `bb_upper_{p}`, ...). Any key
  accepts `@k` to read the value `k` bars earlier (`rsi_14@1`). Values are
  `None` while warm-up is incomplete;
- `snapshot.structure` — `StructureSnapshot`: confirmed swing trend, regime,
  ATR percentile, confirmed swings, confirmed supply/demand zones, candlestick
  patterns on the bar, nearest S/R;
- `filters` — `FilterContext` with news events, other open exposure,
  correlations and quotes for the hard filters.

`MarketSeries` precomputes the indicator and structure series once per candle
array; every value at index `i` is computed from bars `0..i` only, so appending
future bars cannot change a snapshot or a decision (asserted in
`tests/test_strategy_context.py` and `tests/test_strategies.py`). The snapshot
functions are checked to equal the per-prefix Phase 2 functions
(`assess_trend`, `classify_regime`, `find_zones`, `build_feature_vector`).

`decision_time` is the bar close: `bar.ts + timeframe`. A decision made at bar
`i` may therefore only fill at bar `i+1`'s open or later.

### Output: `SignalCandidate`

| Field | Meaning |
|---|---|
| `symbol`, `timeframe`, `strategy_id`, `strategy_version` | provenance |
| `direction` (`long`/`short`), `side` (`buy`/`sell`) | trade side |
| `decision_time`, `bar_index` | bar close the decision was made on |
| `entry_low`, `entry_high` | acceptable entry band: reference ± `entry_zone_atr` × ATR |
| `reference_price` | decision-bar close, the anchor for the plan |
| `stop_loss` | rule-defined stop (below reference for longs, above for shorts) |
| `take_profit_1/2/3` | reference ± `tp{1,2,3}_rr` × risk (`risk = |reference − stop|`) |
| `rr`, `rr_tp2`, `rr_tp3` | computed from the plan (`|tp − reference| / risk`); validated in `__post_init__` |
| `invalidation`, `invalidation_price` | plain-language invalidation and its price |
| `expires_at` | `decision_time + valid_bars × timeframe` (default 1 bar) |
| `rationale` | structured: `{strategy_id, strategy_version, timeframe, conditions: {name: bool}, values: {...}, params: {...}}` |
| `params` | full parameter dict of the version that emitted the signal |

`SignalCandidate.__post_init__` rejects an inconsistent plan: prices must be
positive and ordered (`stop < reference < tp1 < tp2 < tp3` for longs, mirrored
for shorts), `rr` must equal the plan's own TP1 reward/risk and
`rr ≤ rr_tp2 ≤ rr_tp3`. `to_dict()` is JSON-serialisable.

### Take-profit ladder

TP1/TP2/TP3 are fixed R multiples of the stop distance (`tp1_rr < tp2_rr <
tp3_rr`, validated in `StrategyParams`). Defaults sit above the risk gate's
default `min_rr = 1.5` so entry costs (spread, slippage) do not push the
fill-time RR below the floor. Any change to a default is a new parameter set;
`version` identifies the rule code.

### Hard filters (always applied)

After a setup exists, `base.apply_hard_filters` runs the Phase 2 hard filters
from `market/filters.py` (`evaluate_hard_filters`) on
`OrderIntent(symbol, side, ts=decision_time, strategy_kind="directional")`:

1. arbitrage/latency strategy rejection (all three strategies are directional);
2. news blackout (± 15 min around high-impact events, configurable);
3. conflicting exposure (opposite open position on the same or correlated symbol);
4. quote freshness and cross-venue arbitrage on any supplied quotes.

If any filter fires, the decision has `setup_found=True`, `candidate=None`,
`blocked_by_filter=True`, `filter_result` with the reasons, and `reasons`
starting with `filter:<reason>`. A filtered setup is never emitted as a signal.

### No lookahead

Rules read `snapshot.features` (causal), `snapshot.structure` (confirmed swings
and zones only), and `candles[0..index]` for lookback windows (`low`s/`high`s).
Nothing reads a bar after `index`. Tests assert that truncating the series at
any index gives the same decision.

---

## Spec: `trend_pullback` v1.0.0

Buy a pullback to the fast EMA in an established uptrend; mirror for shorts.

**Parameters** (`TrendPullbackParams`)

| Parameter | Default | Meaning |
|---|---|---|
| `ema_fast`, `ema_slow`, `ema_trend` | 21, 50, 200 (`None` disables) | EMA stack |
| `rsi_period` | 14 | RSI period |
| `rsi_long_min/max` | 40 / 65 | long RSI band |
| `rsi_short_min/max` | 35 / 60 | short RSI band |
| `pullback_lookback` | 3 | bars searched for the pullback touch |
| `stop_lookback` | 5 | bars searched for the stop anchor |
| `stop_atr_buffer` | 0.5 | stop buffer in ATR beyond the anchor |
| `atr_period` | 14 | ATR period |
| `max_extension_atr` | 2.5 | maximum distance from close to fast EMA in ATR |
| `require_structure_trend` | True | require confirmed swing trend to agree |
| `require_rsi_rising` | True | require RSI non-falling (long) / non-rising (short) vs previous bar |
| `tp1_rr`, `tp2_rr`, `tp3_rr` | 1.8, 3.0, 4.5 | take-profit ladder |
| `entry_zone_atr` | 0.25 | entry zone half-width in ATR |
| `valid_bars` | 1 | signal expiry in bars |

**Long rules** (all must hold at the decision bar close):

1. `ema_fast > ema_slow`, `close > ema_fast`, and (if `ema_trend` set) `ema_slow > ema_trend`.
2. Structure trend is `up` (HH + HL) when `require_structure_trend`.
3. Pullback: `min(low[i − pullback_lookback + 1 .. i]) ≤ ema_fast`.
4. Reclaim: `close > open` (bullish bar) and `close > ema_fast`.
5. RSI: `rsi_long_min ≤ RSI ≤ rsi_long_max`; with `require_rsi_rising`, `RSI ≥ RSI[−1]`.
6. Not extended: `close − ema_fast ≤ max_extension_atr × ATR`.
7. Stop: `min(low[i − stop_lookback + 1 .. i]) − stop_atr_buffer × ATR`;
   must be `> 0` and `< close`.

**Short rules** (mirror): `ema_fast < ema_slow`, `close < ema_fast`,
`ema_slow < ema_trend`; structure trend `down`; `max(high[lookback]) ≥ ema_fast`;
`close < open` and `close < ema_fast`; RSI in the short band and not rising;
`ema_fast − close ≤ max_extension_atr × ATR`; stop
`max(high[stop_lookback]) + stop_atr_buffer × ATR > close`.

**Invalidation**: close beyond the stop; a close back through `ema_slow` also
cancels the trend premise (stated in the invalidation text).

**Rationale conditions recorded**: `ema_stack_up`, `structure_trend_up`,
`pullback_touched_fast_ema`, `bullish_reclaim`, `rsi_in_band`, `rsi_rising`,
`not_extended` (mirrored names for shorts). Values include the EMAs, RSI
(now/previous), ATR, recent low/high, stop anchors and extension in ATR.

**Notes**: needs `ema_slow`+ bars of warm-up (and `ema_trend` bars when set;
the default 200 needs 200 closed bars before the first signal). On the 260-bar
Phase 2 fixture the default parameters cannot trade; the sample and smoke tests
use `ema_trend=None` and shorter EMAs for that reason.

---

## Spec: `range_fade` v1.0.0

Fade the first touch of a demand or supply zone edge while the market ranges.

**Parameters** (`RangeFadeParams`)

| Parameter | Default | Meaning |
|---|---|---|
| `atr_period`, `rsi_period` | 14, 14 | indicator periods |
| `rsi_long_max` | 40 | long requires RSI ≤ this |
| `rsi_short_min` | 60 | short requires RSI ≥ this |
| `touch_atr` | 0.1 | how close (in ATR) the bar must come to the zone edge to count as a touch |
| `max_close_beyond_atr` | 1.0 | maximum distance of the close beyond the zone's far edge, in ATR |
| `stop_atr_buffer` | 0.5 | stop buffer beyond the zone edge |
| `min_zone_age_bars` | 3 | zone confirmation must be at least this many bars old |
| `max_zone_age_bars` | 120 | older zones are ignored |
| `require_regime_ranging` | True | regime must be `ranging` |
| `require_reversal_candle` | True | close must reverse back into the range |
| `tp1_rr`, `tp2_rr`, `tp3_rr` | 1.7, 2.6, 3.6 | take-profit ladder |
| `entry_zone_atr` | 0.25 | entry zone half-width in ATR |
| `valid_bars` | 1 | signal expiry in bars |

**Zone source**: Phase 2 `structure.find_zones` — a confirmed swing low (high)
followed within 3 bars by a close more than 1.5 × ATR beyond it. Zone spans the
swing bar's low to its body top (demand) or body bottom to high (supply).
`confirmed_index` is the bar where the impulse confirmed it; only zones with
`confirmed_index ≤ index` are visible.

**Long rules**:

1. Regime is `ranging` (structure trend ranging and ATR percentile below the
   high-volatility threshold) when `require_regime_ranging`.
2. A confirmed demand zone exists with
   `min_zone_age_bars ≤ index − confirmed_index ≤ max_zone_age_bars` and no bar
   from `confirmed_index` to `index − 1` closed below `zone.low` (zone not broken).
3. Touch and hold: `low ≤ zone.high + touch_atr × ATR`,
   `close > zone.low`, and `close − zone.high ≤ max_close_beyond_atr × ATR`.
4. Reversal: `close > open` (when required) and `RSI ≤ rsi_long_max`.
5. Stop: `zone.low − stop_atr_buffer × ATR`, below the close.
6. If several demand zones qualify, the one with the highest `zone.high` is used.

**Short rules** (mirror): regime ranging; unbroken supply zone with a bar
`high ≥ zone.low − touch_atr × ATR`, `close < zone.high`,
`zone.low − close ≤ max_close_beyond_atr × ATR`; `close < open`;
`RSI ≥ rsi_short_min`; stop `zone.high + stop_atr_buffer × ATR`; nearest zone
(lowest `zone.low`) wins.

**Invalidation**: a close beyond the zone edge (stop level) invalidates the
zone; the range premise also fails if price closes out of the range.

**Rationale conditions recorded**: `regime_ranging`, `demand_zone_confirmed`,
`zone_not_broken`, `zone_touched`, `bullish_reversal_candle`,
`rsi_below_long_max` (mirrored for shorts). Values include the zone bounds,
zone confirmation index, zone age in bars and the ATR percentile.

**Notes**: needs the ATR warm-up (14+ bars) and at least one confirmed zone;
zones usually appear after ~20–50 bars.

---

## Spec: `breakout_volume` v1.0.0

Trade a close through the prior channel high/low on above-average volume with a
strong close.

**Parameters** (`BreakoutParams`)

| Parameter | Default | Meaning |
|---|---|---|
| `breakout_lookback` | 20 | bars in the prior channel (current bar excluded) |
| `volume_ma_period` | 20 | volume SMA period |
| `volume_mult` | 1.5 | required volume vs volume SMA |
| `atr_period` | 14 | ATR period |
| `stop_atr_mult` | 1.5 | stop distance in ATR from the close |
| `min_close_location` | 0.5 | minimum close location in the bar for longs (`1 − x` for shorts) |
| `min_atr_pct` | 0.0 | ATR / close floor (0 disables) |
| `tp1_rr`, `tp2_rr`, `tp3_rr` | 2.0, 3.0, 5.0 | take-profit ladder |
| `entry_zone_atr` | 0.3 | entry zone half-width in ATR |
| `valid_bars` | 1 | signal expiry in bars |

**Long rules**:

1. `prior_high = max(high[i − breakout_lookback .. i − 1])`; requires `index ≥ breakout_lookback`.
2. `close > prior_high`.
3. Volume: `volume ≥ volume_mult × volume_sma(volume_ma_period)` (SMA must exist and be positive).
4. Strong close: `(close − low) / (high − low) ≥ min_close_location`.
5. Volatility floor: `ATR / close ≥ min_atr_pct`.
6. Stop: `close − stop_atr_mult × ATR` (must be positive and below the close).

**Short rules** (mirror): `prior_low = min(low[i − lookback .. i − 1])`,
`close < prior_low`, same volume rule, close location
`≤ 1 − min_close_location`, ATR floor, stop `close + stop_atr_mult × ATR`.

**Invalidation**: a close back through the broken channel level (stated with
the stop price in the invalidation text).

**Rationale conditions recorded**: `close_above_prior_high`, `volume_confirmed`,
`strong_close`, `atr_floor` (mirrored for shorts). Values include prior
high/low, ATR, volume, volume SMA, volume ratio, close location and ATR as a
fraction of price.

**Notes**: needs `max(breakout_lookback, volume_ma_period)` bars plus ATR
warm-up. On the Phase 2 fixture it emits 5 signals across 260 hourly bars with
default parameters.
