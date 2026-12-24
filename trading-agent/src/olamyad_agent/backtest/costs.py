"""Transaction-cost model for the backtester (Phase 3).

All strategy levels (entry reference, stop, take profits) are mid-market
prices. Costs applied on every fill:

- **spread**: ``spread_bps`` total, charged half on each side of the market
  (buy pays up, sell receives less).
- **slippage**: ``slippage_bps`` adverse, on market-type fills only (entry,
  stop exits, end-of-data exits). Limit targets do not slip.
- **fees**: ``taker_fee_bps`` on market fills (entry, stop, end-of-data) and
  ``maker_fee_bps`` on limit take-profit fills.

Conservative fill rules:

- A stop that gaps through (bar open beyond the stop) fills at the open, not
  at the stop level: long stop mid = min(stop, open), short = max(stop, open).
- A take-profit limit gapped through fills at the open adjusted by the half
  spread, never worse than the limit level:
  long (sell limit) = max(level, open * (1 - half_spread)), short (buy limit)
  = min(level, open * (1 + half_spread)).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from ..risk.models import Direction


def _non_negative(value: float, name: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    if value < 0:
        raise ValueError(f"{name} must be non-negative, got {value!r}")
    return float(value)


@dataclass(frozen=True)
class CostModel:
    """Fees (bps), full spread (bps) and adverse slippage (bps)."""

    taker_fee_bps: float = 5.0
    maker_fee_bps: float = 2.0
    spread_bps: float = 2.0
    slippage_bps: float = 1.0

    def __post_init__(self) -> None:
        _non_negative(self.taker_fee_bps, "taker_fee_bps")
        _non_negative(self.maker_fee_bps, "maker_fee_bps")
        _non_negative(self.spread_bps, "spread_bps")
        _non_negative(self.slippage_bps, "slippage_bps")

    @property
    def half_spread_rate(self) -> float:
        return self.spread_bps / 2.0 / 10_000.0

    @property
    def slippage_rate(self) -> float:
        return self.slippage_bps / 10_000.0

    @property
    def taker_rate(self) -> float:
        return self.taker_fee_bps / 10_000.0

    @property
    def maker_rate(self) -> float:
        return self.maker_fee_bps / 10_000.0

    # -- fill prices --------------------------------------------------------
    def entry_fill(self, mid: float, direction: Direction) -> float:
        """Market entry: buy pays the ask plus slippage, sell receives the bid minus."""
        adverse = self.half_spread_rate + self.slippage_rate
        if direction is Direction.LONG:
            return mid * (1.0 + adverse)
        return mid * (1.0 - adverse)

    def market_exit_fill(self, mid: float, direction: Direction) -> float:
        """Market exit (stop, end of data): long sells, short buys, both adverse."""
        adverse = self.half_spread_rate + self.slippage_rate
        if direction is Direction.LONG:
            return mid * (1.0 - adverse)
        return mid * (1.0 + adverse)

    def stop_trigger_mid(self, stop: float, bar_open: float, direction: Direction) -> float:
        """Mid price at which a stop fills when the bar reaches it (gap-aware)."""
        if direction is Direction.LONG:
            return min(stop, bar_open)
        return max(stop, bar_open)

    def limit_tp_fill(self, level: float, bar_open: float, direction: Direction) -> float:
        """Fill price of a take-profit limit order (gap-aware, maker, no slippage)."""
        if direction is Direction.LONG:
            return max(level, bar_open * (1.0 - self.half_spread_rate))
        return min(level, bar_open * (1.0 + self.half_spread_rate))

    # -- fees ---------------------------------------------------------------
    def fee(self, quantity: float, price: float, *, maker: bool) -> float:
        rate = self.maker_rate if maker else self.taker_rate
        return quantity * price * rate


__all__ = ["CostModel"]
