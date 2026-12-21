"""Aggregation of raw ticks into own candles (M1/M2/M3/M5/M15).

The otc book of Pocket Option stamps bars with the broker clock (UTC+2).
Since every supported timeframe divides 7200, bar boundaries are identical in
both clocks; we keep the broker clock internally and convert on demand
(see :meth:`otcbot.config.Config.to_utc`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

TF_LABELS = {60: "M1", 120: "M2", 180: "M3", 300: "M5", 900: "M15"}


def tf_label(tf: int) -> str:
    if tf in TF_LABELS:
        return TF_LABELS[tf]
    if tf % 3600 == 0:
        return f"H{tf // 3600}"
    return f"{tf}s"


def align_bar(ts: int, tf: int) -> int:
    """Bar start timestamp for a tick timestamp, aligned to timeframe borders."""
    if tf <= 0:
        raise ValueError("timeframe must be positive")
    return (ts // tf) * tf


@dataclass
class Candle:
    symbol: str
    tf: int
    time: int  # bar start, broker clock
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0  # tick volume
    tick_count: int = 0
    closed: bool = False

    def as_row(self, source: str, received_at: float | None = None) -> dict:
        return {
            "symbol": self.symbol,
            "tf": self.tf,
            "time": self.time,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
            "tick_count": self.tick_count,
            "closed": int(self.closed),
            "source": source,
            "received_at": received_at,
        }


@dataclass
class _OpenBar:
    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    tick_count: int = 0
    last_tick_key: tuple[int, float] | None = None


@dataclass
class TickResult:
    """Result of feeding one tick into the aggregator."""

    closed_candles: list[Candle] = field(default_factory=list)
    gaps: int = 0
    late_ticks: int = 0
    duplicates: int = 0


class CandleAggregator:
    """Builds own candles from a tick stream.

    * one open bar per (symbol, timeframe)
    * a bar is closed when a tick of a later bar arrives
    * duplicate ticks (same symbol+time+price) do not inflate tick volume
    * late ticks (older than the current open bar) are counted, not applied
    """

    def __init__(self, timeframes: Iterable[int] = (60, 120, 180, 300, 900)) -> None:
        self.timeframes = sorted(set(int(t) for t in timeframes))
        self._bars: dict[tuple[str, int], _OpenBar] = {}
        self._last_key: dict[str, tuple[int, float]] = {}
        self.ticks_seen = 0
        self.duplicates = 0
        self.late_ticks = 0
        self.gaps = 0

    # -- internals --------------------------------------------------------
    def _apply(self, bar: _OpenBar, price: float, tick_key: tuple[int, float] | None) -> None:
        bar.high = max(bar.high, price)
        bar.low = min(bar.low, price)
        bar.close = price
        bar.volume += 1.0
        bar.tick_count += 1
        bar.last_tick_key = tick_key

    def _close(self, symbol: str, tf: int) -> Candle | None:
        bar = self._bars.pop((symbol, tf), None)
        if bar is None:
            return None
        return Candle(
            symbol=symbol,
            tf=tf,
            time=bar.time,
            open=bar.open,
            high=bar.high,
            low=bar.low,
            close=bar.close,
            volume=bar.volume,
            tick_count=bar.tick_count,
            closed=True,
        )

    # -- public API -------------------------------------------------------
    def add_tick(self, symbol: str, ts: int, price: float) -> TickResult:
        """Feed one tick. Returns closed candles, gap and duplicate counters."""
        result = TickResult()
        self.ticks_seen += 1
        tick_key = (ts, price)
        last = self._last_key.get(symbol)
        if last is not None and last == tick_key:
            self.duplicates += 1
            result.duplicates = 1
            return result
        self._last_key[symbol] = tick_key

        for tf in self.timeframes:
            bar_time = align_bar(ts, tf)
            key = (symbol, tf)
            bar = self._bars.get(key)
            if bar is None:
                self._bars[key] = _OpenBar(
                    time=bar_time, open=price, high=price, low=price, close=price, volume=1.0, tick_count=1
                )
                continue
            if bar_time == bar.time:
                self._apply(bar, price, tick_key)
                continue
            if bar_time < bar.time:
                # late tick - already closed bar, ignore but count
                self.late_ticks += 1
                result.late_ticks += 1
                continue
            # new bar: close the previous one
            closed = self._close(symbol, tf)
            if closed is not None:
                result.closed_candles.append(closed)
            missing = (bar_time - bar.time) // tf - 1
            if missing > 0:
                self.gaps += int(missing)
                result.gaps += int(missing)
            self._bars[key] = _OpenBar(
                time=bar_time, open=price, high=price, low=price, close=price, volume=1.0, tick_count=1
            )
        return result

    def current_candles(self) -> list[Candle]:
        """Snapshot of the currently open (unclosed) bars."""
        out: list[Candle] = []
        for (symbol, tf), bar in self._bars.items():
            out.append(
                Candle(
                    symbol=symbol,
                    tf=tf,
                    time=bar.time,
                    open=bar.open,
                    high=bar.high,
                    low=bar.low,
                    close=bar.close,
                    volume=bar.volume,
                    tick_count=bar.tick_count,
                    closed=False,
                )
            )
        out.sort(key=lambda c: (c.symbol, c.tf, c.time))
        return out

    def flush(self) -> list[Candle]:
        """Close all open bars (end of session)."""
        out: list[Candle] = []
        for symbol, tf in list(self._bars.keys()):
            closed = self._close(symbol, tf)
            if closed is not None:
                out.append(closed)
        out.sort(key=lambda c: (c.symbol, c.tf, c.time))
        return out

    def symbols(self) -> list[str]:
        return sorted({symbol for symbol, _ in self._bars})


def candles_from_ticks(
    ticks: Iterable[tuple[int, float]], tf: int, symbol: str = "TEST"
) -> list[Candle]:
    """Helper: aggregate a list of (ts, price) into closed candles."""
    agg = CandleAggregator([tf])
    out: list[Candle] = []
    for ts, price in sorted(ticks):
        out.extend(agg.add_tick(symbol, ts, price).closed_candles)
    out.extend(agg.flush())
    out.sort(key=lambda c: c.time)
    return out


def pseudo_ticks_from_bars(bars: Iterable[dict]) -> list[tuple[int, float]]:
    """Represent REST bars by four synthetic ticks (open, high, low, close).

    Used in poll mode: the free tier gives us bars, not ticks, so we rebuild a
    tick-like series from the bars and aggregate it with our own logic. The
    result is clearly marked as derived data (``own_poll``).
    """
    ticks: list[tuple[int, float]] = []
    for bar in bars:
        base = int(bar["time"])
        ticks.append((base, float(bar["open"])))
        ticks.append((base + 1, float(bar["high"])))
        ticks.append((base + 2, float(bar["low"])))
        ticks.append((base + 3, float(bar["close"])))
    return ticks


def detect_gaps(bar_times: Iterable[int], tf: int) -> list[int]:
    """Return the missing bar start times inside the covered range."""
    times = sorted(set(bar_times))
    missing: list[int] = []
    for prev, cur in zip(times, times[1:]):
        step = tf
        t = prev + step
        while t < cur:
            missing.append(t)
            t += step
    return missing
