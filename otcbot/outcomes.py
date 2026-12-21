"""Расчёт фактических исходов сигналов.

Исход сигнала известен только после того, как закрылся бар экспирации:
сравниваем цену закрытия бара с ценой входа. Пока бар не закрыт - исхода нет,
и статистика честно показывает «исход ещё не наступил».
"""

from __future__ import annotations

import logging
import time

from .config import Config
from .storage import Storage

log = logging.getLogger(__name__)


async def resolve_outcomes(
    storage: Storage,
    cfg: Config,
    pair: str | None = None,
    limit: int = 200,
    now: float | None = None,
) -> int:
    """Проставить исходы (UP/DOWN) сигналам, у которых бар экспирации закрыт.

    Возвращает количество обновлённых исходов.
    """
    now = now or time.time()
    now_broker = now + cfg.utc_offset
    rows = await storage.list_signals(limit=limit, pair=pair)
    resolved = 0
    for row in rows:
        if row.get("outcome"):
            continue
        expiry = int(row.get("expiry_ts") or 0)
        tf = int(row.get("timeframe") or 0)
        entry = row.get("entry_price")
        if not expiry or not tf or entry is None:
            continue
        if expiry > now_broker:
            continue  # бар экспирации ещё не закрыт
        bar = await storage.candle_at(row["pair"], tf, expiry - tf)
        if not bar:
            continue  # бар ещё не в базе
        close = float(bar["close"])
        result = "UP" if close > float(entry) else "DOWN"
        await storage.save_outcome(int(row["id"]), result, float(entry), close, expiry)
        resolved += 1
    if resolved:
        log.info("проставлено исходов: %d", resolved)
    return resolved
