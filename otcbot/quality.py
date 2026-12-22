"""Quality and latency metrics for the collected feed.

Delay model
-----------
The otc book stamps events with the broker clock (UTC+2). A tick therefore
carries a broker timestamp; the real delay of the tick is

    delay = received_at - (event_time + 7200)

where received_at is our local wall clock (UTC). The result contains network
latency plus clock drift; a negative value means our clock is ahead of the
broker's.
"""

from __future__ import annotations

import statistics
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

from .candles import detect_gaps


@dataclass
class DelayStats:
    samples: int = 0
    last_delay: float | None = None
    median: float | None = None
    p95: float | None = None
    max: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "samples": self.samples,
            "last_delay_sec": self.last_delay,
            "median_delay_sec": self.median,
            "p95_delay_sec": self.p95,
            "max_delay_sec": self.max,
        }


def tick_delay(received_at: float, event_time: int, utc_offset: int = 7200) -> float:
    """Delay of one tick in seconds (network + clock drift)."""
    return received_at - (event_time + utc_offset)


def estimate_rtt(samples: Iterable[float]) -> float | None:
    """Rough RTT estimate: the smallest observed delay is the cleanest sample."""
    values = [s for s in samples]
    if not values:
        return None
    return min(values)


class DelayTracker:
    """Rolling delay statistics."""

    def __init__(self, window: int = 500, utc_offset: int = 7200) -> None:
        self.window = window
        self.utc_offset = utc_offset
        self._delays: list[float] = []
        self.stats = DelayStats()

    def add(self, received_at: float, event_time: int) -> float:
        delay = tick_delay(received_at, event_time, self.utc_offset)
        self._delays.append(delay)
        if len(self._delays) > self.window:
            self._delays.pop(0)
        ordered = sorted(self._delays)
        self.stats = DelayStats(
            samples=len(ordered),
            last_delay=delay,
            median=statistics.median(ordered),
            p95=ordered[min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))],
            max=ordered[-1],
        )
        return delay

    @property
    def rtt_estimate(self) -> float | None:
        return estimate_rtt(self._delays)


def is_stale(last_event_time: int | None, now: float | None = None, utc_offset: int = 7200,
             threshold_sec: int = 60) -> bool:
    """True when the newest tick is older than threshold_sec."""
    if last_event_time is None:
        return True
    now = now if now is not None else time.time()
    age = now - (last_event_time + utc_offset)
    return age > threshold_sec


def gap_report(bar_times: Iterable[int], tf: int) -> dict[str, Any]:
    """Report missing bars inside the covered range."""
    times = sorted(set(bar_times))
    missing = detect_gaps(times, tf)
    covered = (times[-1] - times[0]) // tf + 1 if times else 0
    return {
        "bars": len(times),
        "missing_bars": len(missing),
        "missing_examples": missing[:10],
        "coverage": (covered - len(missing)) / covered if covered else None,
        "first_bar": times[0] if times else None,
        "last_bar": times[-1] if times else None,
    }


@dataclass
class HealthSnapshot:
    """Everything /status and /quality need."""

    mode: str
    venue: str
    symbols: list[str] = field(default_factory=list)
    online: bool = False
    last_tick_time: int | None = None
    last_tick_received_at: float | None = None
    last_tick_price: float | None = None
    age_sec: float | None = None
    delay: DelayStats = field(default_factory=DelayStats)
    rtt_estimate: float | None = None
    stale: bool = True
    reconnects: int = 0
    errors: int = 0
    dropped_events: int = 0
    gaps: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, Any] | None = None
    uptime_sec: float | None = None
    counters: dict[str, float] = field(default_factory=dict)
    db_counts: dict[str, int] = field(default_factory=dict)
    note: str | None = None
    provider: str = "otcharts"
    broker: str = "pocketoption"
    data_delay_min: int = 0
    #: Состояние аккаунтов OTCFeed (по каждому аккаунту).
    accounts: list[dict[str, Any]] = field(default_factory=list)
    accounts_count: int = 0
    #: Режим источника по парам: "key" или "preview".
    source_modes: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        data = {
            "mode": self.mode,
            "venue": self.venue,
            "symbols": self.symbols,
            "online": self.online,
            "last_tick_time": self.last_tick_time,
            "last_tick_received_at": self.last_tick_received_at,
            "last_tick_price": self.last_tick_price,
            "age_sec": self.age_sec,
            "delay": self.delay.as_dict(),
            "rtt_estimate_sec": self.rtt_estimate,
            "stale": self.stale,
            "reconnects": self.reconnects,
            "errors": self.errors,
            "dropped_events": self.dropped_events,
            "gaps": self.gaps,
            "usage": self.usage,
            "uptime_sec": self.uptime_sec,
            "counters": self.counters,
            "db_counts": self.db_counts,
            "note": self.note,
            "provider": self.provider,
            "broker": self.broker,
            "data_delay_min": self.data_delay_min,
            "accounts": self.accounts,
            "accounts_count": self.accounts_count,
            "source_modes": dict(self.source_modes),
        }
        return data


async def _source_modes(storage) -> dict[str, str]:
    """Режим источника по парам (key/preview) из сохранённого пула."""
    raw = None
    try:
        raw = await storage.get_meta("otcfeed_accounts_state")
    except Exception:  # pragma: no cover - база может быть недоступна
        raw = None
    if not raw:
        return {}
    try:
        import json as _json

        data = _json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    modes = data.get("modes")
    if not isinstance(modes, dict):
        return {}
    out: dict[str, str] = {}
    for symbol, mode in modes.items():
        text = str(mode)
        if text in ("key", "preview"):
            out[str(symbol)] = text
    return out


async def _accounts_status(storage, count: int) -> list[dict[str, Any]]:
    """Состояние аккаунтов OTCFeed из сохранённого в базе пула."""
    raw = None
    try:
        raw = await storage.get_meta("otcfeed_accounts_state")
    except Exception:  # pragma: no cover - база может быть недоступна
        raw = None
    if not raw:
        return []
    try:
        import json as _json

        data = _json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, dict):
        return []
    accounts = data.get("accounts")
    if not isinstance(accounts, list):
        return []
    charts_limit = int(data.get("charts_limit") or 5)
    requests_limit = int(data.get("requests_limit") or 2000)
    out: list[dict[str, Any]] = []
    for index, acc in enumerate(accounts):
        if not isinstance(acc, dict):
            continue
        charts = acc.get("charts") or []
        requests = int(acc.get("requests") or 0)
        out.append(
            {
                "index": int(acc.get("index", index)),
                "charts_used": len(charts),
                "charts_limit": charts_limit,
                "charts_remaining": max(0, charts_limit - len(charts)),
                "symbols": [str(s) for s in charts],
                "requests_used": requests,
                "requests_limit": requests_limit,
                "requests_remaining": max(0, requests_limit - requests),
                "exhausted": bool(acc.get("exhausted")),
            }
        )
    return out


async def build_snapshot(
    storage,
    cfg,
    tracker: DelayTracker | None = None,
    online: bool = False,
    reconnects: int = 0,
    errors: int = 0,
    dropped: int = 0,
    started_at: float | None = None,
    usage: dict[str, Any] | None = None,
) -> HealthSnapshot:
    """Build a health snapshot out of the database and live counters."""
    now = time.time()
    last = await storage.last_tick()
    snap = HealthSnapshot(
        mode=cfg.mode,
        venue=cfg.venue,
        symbols=list(cfg.symbols),
        online=online,
        reconnects=reconnects,
        errors=errors,
        dropped_events=dropped,
        usage=usage,
        counters=await storage.get_counters(),
        db_counts=await storage.counts(),
        uptime_sec=(now - started_at) if started_at else None,
    )
    snap.provider = cfg.provider
    snap.broker = cfg.broker
    snap.data_delay_min = int(cfg.data_delay_min) if cfg.provider == "otcfeed" else 0
    snap.accounts_count = max(1, len(getattr(cfg, "otcfeed_keys", []) or []))
    if snap.provider == "otcfeed":
        snap.accounts = await _accounts_status(storage, snap.accounts_count)
        snap.source_modes = await _source_modes(storage)
    if tracker is not None:
        snap.delay = tracker.stats
        snap.rtt_estimate = tracker.rtt_estimate
    if last:
        snap.last_tick_time = int(last["time"])
        snap.last_tick_received_at = float(last["received_at"])
        snap.last_tick_price = float(last["price"])
        snap.age_sec = now - float(last["received_at"])
        snap.stale = is_stale(int(last["time"]), now, cfg.utc_offset, cfg.stale_threshold_sec)
    else:
        snap.stale = True
        snap.age_sec = None
    gaps: dict[str, Any] = {}
    for tf in cfg.timeframes:
        candles = await storage.candles(cfg.symbols[0], tf, limit=500)
        gaps[f"tf_{tf}"] = gap_report([int(c["time"]) for c in candles], tf)
    snap.gaps = gaps
    return snap
