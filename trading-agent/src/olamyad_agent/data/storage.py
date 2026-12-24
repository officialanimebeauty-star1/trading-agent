"""Candle persistence: upsert with ON CONFLICT, range reads, stored gap detection, staleness."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.models import Candle as CandleRow
from .gaps import find_gaps, is_stale
from .schemas import Candle, Gap, Timeframe, ensure_utc

_CHUNK = 500


def _as_utc(dt: datetime) -> datetime:
    """SQLite drops tzinfo; stored timestamps are always UTC by contract."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _dialect_insert(dialect_name: str):
    if dialect_name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
        return insert
    if dialect_name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
        return insert
    raise NotImplementedError(f"upsert not implemented for dialect {dialect_name!r}")


def upsert_candles(
    session: Session,
    venue: str,
    symbol: str,
    timeframe: Timeframe,
    candles: list[Candle],
) -> int:
    """Insert or update candles keyed by (venue, symbol, timeframe, ts). Returns rows processed."""
    if not candles:
        return 0
    insert_fn = _dialect_insert(session.get_bind().dialect.name)
    processed = 0
    for i in range(0, len(candles), _CHUNK):
        chunk = candles[i : i + _CHUNK]
        rows = [
            {
                "venue": venue,
                "symbol": symbol,
                "timeframe": timeframe.value,
                "ts": c.ts.astimezone(timezone.utc),
                "open": c.open,
                "high": c.high,
                "low": c.low,
                "close": c.close,
                "volume": c.volume,
                "created_at": datetime.now(timezone.utc),
            }
            for c in chunk
        ]
        stmt = insert_fn(CandleRow.__table__).values(rows)
        stmt = stmt.on_conflict_do_update(
            index_elements=["venue", "symbol", "timeframe", "ts"],
            set_={
                "open": stmt.excluded.open,
                "high": stmt.excluded.high,
                "low": stmt.excluded.low,
                "close": stmt.excluded.close,
                "volume": stmt.excluded.volume,
            },
        )
        session.execute(stmt)
        processed += len(chunk)
    session.flush()
    return processed


def get_candles(
    session: Session,
    venue: str,
    symbol: str,
    timeframe: Timeframe,
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int | None = None,
) -> list[Candle]:
    """Read candles oldest-first, optionally bounded by [start, end] inclusive."""
    stmt = select(CandleRow).where(
        CandleRow.venue == venue,
        CandleRow.symbol == symbol,
        CandleRow.timeframe == timeframe.value,
    )
    if start is not None:
        stmt = stmt.where(CandleRow.ts >= ensure_utc(start))
    if end is not None:
        stmt = stmt.where(CandleRow.ts <= ensure_utc(end))
    stmt = stmt.order_by(CandleRow.ts.asc())
    if limit is not None:
        stmt = stmt.limit(limit)
    rows = session.scalars(stmt).all()
    return [
        Candle(
            ts=_as_utc(r.ts),
            open=float(r.open),
            high=float(r.high),
            low=float(r.low),
            close=float(r.close),
            volume=float(r.volume),
        )
        for r in rows
    ]


def latest_candle_ts(
    session: Session, venue: str, symbol: str, timeframe: Timeframe
) -> datetime | None:
    stmt = (
        select(CandleRow.ts)
        .where(
            CandleRow.venue == venue,
            CandleRow.symbol == symbol,
            CandleRow.timeframe == timeframe.value,
        )
        .order_by(CandleRow.ts.desc())
        .limit(1)
    )
    ts = session.scalars(stmt).first()
    return _as_utc(ts) if ts is not None else None


def find_stored_gaps(
    session: Session,
    venue: str,
    symbol: str,
    timeframe: Timeframe,
    start: datetime,
    end: datetime,
) -> list[Gap]:
    """Detect missing bars between start and end from what is stored."""
    candles = get_candles(session, venue, symbol, timeframe, start=start, end=end)
    return find_gaps([c.ts for c in candles], timeframe, start, end)


def stored_data_is_stale(
    session: Session,
    venue: str,
    symbol: str,
    timeframe: Timeframe,
    now: datetime | None = None,
    max_age_bars: float = 2.0,
) -> bool:
    last_ts = latest_candle_ts(session, venue, symbol, timeframe)
    return is_stale(last_ts, timeframe, now=now, max_age_bars=max_age_bars)
