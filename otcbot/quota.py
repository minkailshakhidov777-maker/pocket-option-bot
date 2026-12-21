"""Квотный менеджер OTCharts.

На бесплатном тарифе (Free) - 200 запросов в первый месяц. Это очень мало:
примерно 6 запросов в сутки. Поэтому коллектор:

* опрашивает ``/v1/usage`` не чаще одного раза за окно опроса; сама
  проверка квоты OTCharts не тарифицируется (её используем только для
  показа остатка, а не как источник данных);
* при израсходовании >= 80% квоты (160 из 200) останавливает опрос до
  следующего окна и пишет понятное предупреждение;
* считает и SSE-потоки: открытие потока = 1 слот (Lite - 7000 запросов/день,
  сброс в полночь UTC);
* при 429 ждёт ``Retry-After``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

WARN_RATIO = 0.8
FREE_MONTHLY_LIMIT = 200


@dataclass
class UsageState:
    """Состояние квоты (значения могут быть неизвестны - тогда None)."""

    used: int | None = None
    limit: int | None = None
    streams_used: int | None = None
    streams_limit: int | None = None
    raw: dict[str, Any] | None = None

    @property
    def percent(self) -> float | None:
        if self.used is None or not self.limit:
            return None
        return self.used / self.limit

    @property
    def known(self) -> bool:
        return self.used is not None and self.limit is not None

    def as_dict(self) -> dict[str, Any]:
        return {
            "used": self.used,
            "limit": self.limit,
            "percent": self.percent,
            "streams_used": self.streams_used,
            "streams_limit": self.streams_limit,
        }


def parse_usage(payload: Any) -> UsageState:
    """Разобрать ответ ``/v1/usage`` (структура ответа не гарантирована)."""
    if not isinstance(payload, dict):
        return UsageState()
    data: dict[str, Any] = payload
    for key in ("data", "usage", "quota"):
        nested = data.get(key)
        if isinstance(nested, dict):
            data = {**payload, **nested}
            break

    def _int(*names: str) -> int | None:
        for name in names:
            value = data.get(name)
            if isinstance(value, (int, float)):
                return int(value)
            if isinstance(value, dict):
                for inner in ("used", "count", "total", "value"):
                    if isinstance(value.get(inner), (int, float)):
                        return int(value[inner])
        return None

    used = _int("used", "requests_used", "requestsUsed", "count", "total")
    limit = _int("limit", "requests_limit", "requestsLimit", "quota", "max")
    streams_used = _int("streams_used", "streamsUsed", "active_streams", "streams")
    streams_limit = _int("streams_limit", "streamsLimit", "max_streams")
    return UsageState(
        used=used, limit=limit, streams_used=streams_used, streams_limit=streams_limit, raw=payload
    )


def should_pause(state: UsageState, warn_ratio: float = WARN_RATIO) -> tuple[bool, str]:
    """Нужно ли приостановить опрос. Возвращает (пауза, пояснение)."""
    if not state.known:
        return False, ""
    percent = state.percent or 0.0
    if percent >= warn_ratio:
        return True, (
            f"квота израсходована на {percent * 100:.0f}% "
            f"({state.used} из {state.limit} запросов) - опрос приостановлен "
            f"до следующего окна (порог {warn_ratio * 100:.0f}%)"
        )
    if (
        state.streams_used is not None
        and state.streams_limit is not None
        and state.streams_used >= state.streams_limit
    ):
        return True, (
            f"занято {state.streams_used} из {state.streams_limit} потоков - "
            f"новый поток не открываем"
        )
    if percent >= 0.5:
        return False, (
            f"квота израсходована на {percent * 100:.0f}% "
            f"({state.used} из {state.limit}) - экономим запросы"
        )
    return False, ""


class QuotaManager:
    """Следит за квотой и хранит последнее известное состояние в базе."""

    def __init__(self, storage, warn_ratio: float = WARN_RATIO) -> None:
        self.storage = storage
        self.warn_ratio = warn_ratio
        self.state = UsageState()

    async def refresh(self, client) -> UsageState:
        """Обновить состояние квоты (один запрос к /v1/usage)."""
        try:
            payload = await client.fetch_usage()
        except Exception as exc:  # noqa: BLE001 - квота не должна ронять опрос
            log.warning("не удалось получить /v1/usage: %s", exc)
            return self.state
        self.state = parse_usage(payload)
        if self.state.known:
            await self.storage.set_meta("quota_used", str(self.state.used))
            await self.storage.set_meta("quota_limit", str(self.state.limit))
        return self.state

    async def restore(self) -> UsageState:
        """Восстановить последнее известное состояние квоты из базы."""
        used = await self.storage.get_meta("quota_used")
        limit = await self.storage.get_meta("quota_limit")
        if used is not None and limit is not None:
            self.state = UsageState(used=int(used), limit=int(limit))
        return self.state

    def check(self) -> tuple[bool, str]:
        """Проверить, можно ли продолжать опрос."""
        return should_pause(self.state, self.warn_ratio)

    def note_stream_opened(self) -> UsageState:
        """Учесть открытие SSE-потока (1 слот квоты)."""
        used = (self.state.streams_used or 0) + 1
        limit = self.state.streams_limit
        self.state = UsageState(
            used=self.state.used,
            limit=self.state.limit,
            streams_used=used,
            streams_limit=limit,
            raw=self.state.raw,
        )
        return self.state

    def monthly_budget(self, poll_interval_sec: int, symbols: int = 1, requests_per_cycle: int = 1) -> float:
        """Сколько запросов в месяц съест такой режим опроса (простая арифметика)."""
        if poll_interval_sec <= 0:
            return 0.0
        cycles = 30 * 86400 / poll_interval_sec
        return cycles * symbols * requests_per_cycle
