"""History backfill through the documented /v1/candles endpoint.

Paging with ``before=`` works only on paid Build-and-up plans; on the free
tier we can only read the live window. The function reports honestly which
mode was possible.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

from .errors import ProviderError
from .otcharts import OtChartsClient, OtChartsError, OtChartsNotFoundError

log = logging.getLogger(__name__)


@dataclass
class BackfillResult:
    symbol: str
    tf: int
    fetched: int = 0
    stored: int = 0
    pages: int = 0
    paged: bool = False
    exhausted: bool = False
    oldest: int | None = None
    newest: int | None = None
    gaps: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "tf": self.tf,
            "fetched": self.fetched,
            "stored": self.stored,
            "pages": self.pages,
            "paged": self.paged,
            "exhausted": self.exhausted,
            "oldest": self.oldest,
            "newest": self.newest,
            "gaps": self.gaps,
            "error": self.error,
        }


def _rows_from_payload(payload: dict[str, Any], symbol: str, tf: int, source: str) -> list[dict]:
    rows = []
    now = time.time()
    for bar in payload.get("candles", []) or []:
        rows.append(
            {
                "symbol": symbol,
                "tf": tf,
                "time": int(bar["time"]),
                "open": float(bar["open"]),
                "high": float(bar["high"]),
                "low": float(bar["low"]),
                "close": float(bar["close"]),
                "volume": float(bar.get("volume") or 0.0),
                "tick_count": 0,
                "closed": 1,
                "source": source,
                "received_at": now,
            }
        )
    return rows


async def backfill(
    client: OtChartsClient,
    storage,
    symbol: str,
    tf: int,
    venue: str = "otc",
    limit: int = 300,
    max_pages: int = 10,
    allow_paging: bool = True,
    source: str = "otcharts_rest",
) -> BackfillResult:
    """Fetch candles for one symbol/timeframe into the database."""
    result = BackfillResult(symbol=symbol, tf=tf)
    before: int | None = None
    for page in range(max_pages):
        try:
            payload = await client.fetch_candles(symbol, tf=tf, limit=limit, venue=venue, before=before)
        except OtChartsNotFoundError as exc:
            result.error = str(exc)
            return result
        except OtChartsError as exc:
            result.error = str(exc)
            return result
        bars = payload.get("candles", []) or []
        result.pages += 1
        result.fetched += len(bars)
        rows = _rows_from_payload(payload, symbol, tf, source)
        if rows:
            await storage.upsert_candles(rows)
            result.stored += len(rows)
            times = [r["time"] for r in rows]
            result.oldest = min(times) if result.oldest is None else min(result.oldest, min(times))
            result.newest = max(times) if result.newest is None else max(result.newest, max(times))
        result.gaps = payload.get("gaps", {}) or {}
        if payload.get("exhausted") or not bars:
            result.exhausted = bool(payload.get("exhausted"))
            break
        oldest = min(int(b["time"]) for b in bars)
        if not allow_paging:
            break
        before = oldest
        result.paged = True
        if len(bars) < min(limit, 1500):
            break
    return result


async def backfill_provider(
    provider,
    storage,
    symbol: str,
    tf: int,
    limit: int = 5000,
    max_pages: int = 10,
    source: str = "otcfeed_poll",
) -> BackfillResult:
    """Загрузить историю у провайдера (общий интерфейс).

    Для OTCFeed история листается назад параметром ``to`` (Unix UTC),
    максимум 5000 свечей за запрос.
    """
    result = BackfillResult(symbol=symbol, tf=tf)
    to_ts: int | None = None
    for _page in range(max_pages):
        try:
            payload = await provider.candles(symbol, tf=tf, limit=limit, to=to_ts)
        except ProviderError as exc:
            result.error = str(exc)
            return result
        bars = [b for b in (payload.get("candles") or []) if b.get("complete", True)]
        result.pages += 1
        result.fetched += len(bars)
        rows = _rows_from_payload({"candles": bars}, symbol, tf, source)
        if rows:
            await storage.upsert_candles(rows)
            result.stored += len(rows)
            times = [r["time"] for r in rows]
            result.oldest = min(times) if result.oldest is None else min(result.oldest, min(times))
            result.newest = max(times) if result.newest is None else max(result.newest, max(times))
        result.gaps = payload.get("gaps", {}) or {}
        if not bars:
            break
        oldest = min(int(b["time"]) for b in bars)
        to_ts = oldest
        result.paged = True
        if len(bars) < limit:
            break
    return result
