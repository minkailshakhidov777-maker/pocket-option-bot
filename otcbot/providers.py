"""Абстракция провайдера котировок.

Два провайдера с одинаковым интерфейсом:

* ``OTChartsProvider`` - обёртка над существующим клиентом OTCharts
  (REST-опрос + SSE-поток на платном тарифе);
* ``OtcfeedProvider``  - клиент OTCFeed (бесплатный тариф: данные с
  задержкой 15 минут, без потока).

Выбор - переменная окружения ``PROVIDER=otcharts|otcfeed`` (по умолчанию
``otcharts``, чтобы ничего не сломалось).
"""

from __future__ import annotations

import logging
from typing import Any

from .config import Config
from .errors import ProviderError
from .otcharts import OtChartsClient, OtChartsError
from .otcfeed import OtcfeedClient, OtcfeedError, tf_to_remote

log = logging.getLogger(__name__)

PROVIDER_OTCHARTS = "otcharts"
PROVIDER_OTCFEED = "otcfeed"

BROKER_POCKETOPTION = "pocketoption"
BROKER_QUOTEX = "quotex"

#: Префикс книги Pocket Option в OTCFeed.
PO_PREFIX = "po."


def resolve_symbol(provider: Any, broker: str | None, symbol_id: str) -> str:
    """Однозначно сопоставить внутренний id символа с символом провайдера.

    Внутренние id остаются как раньше (``EURUSD_otc``). Для OTCFeed:

    * ``broker=pocketoption`` -> ``po.EURUSD_otc`` (книга PO);
    * ``broker=quotex``       -> ``EURUSD_otc`` (книга Quotex, без префикса).

    Для OTCharts символ не меняется.
    """
    name = provider if isinstance(provider, str) else getattr(provider, "name", "")
    if name != PROVIDER_OTCFEED:
        return symbol_id
    sid = symbol_id
    if sid.startswith(PO_PREFIX):
        sid = sid[len(PO_PREFIX) :]
    book = (broker or BROKER_POCKETOPTION).strip().lower()
    if book == BROKER_POCKETOPTION:
        return f"{PO_PREFIX}{sid}"
    if book == BROKER_QUOTEX:
        return sid
    raise ValueError(f"неизвестный брокер: {broker!r} (доступны: pocketoption, quotex)")


class Provider:
    """Общий интерфейс провайдера котировок."""

    name = "provider"

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    async def __aenter__(self) -> "Provider":
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    # -- данные -----------------------------------------------------------
    async def symbols(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def candles(
        self,
        symbol: str,
        tf: int = 60,
        limit: int = 500,
        before: int | None = None,
        to: int | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    async def fetch_usage(self) -> dict[str, Any]:
        raise NotImplementedError

    async def payout(self, symbol: str) -> float | None:
        return None

    def resolve(self, symbol: str, broker: str | None = None) -> str:
        return resolve_symbol(self.name, broker or getattr(self.cfg, "broker", None), symbol)

    @property
    def delayed_minutes(self) -> int:
        return 0


class OTChartsProvider(Provider):
    """Провайдер OTCharts (существующий функционал, ничего не меняем)."""

    name = PROVIDER_OTCHARTS

    def __init__(self, cfg: Config) -> None:
        super().__init__(cfg)
        self.client = OtChartsClient(
            cfg.api_key, base_url=cfg.base_url, timeout=cfg.request_timeout
        )

    async def start(self) -> None:
        await self.client.start()

    async def close(self) -> None:
        await self.client.close()

    async def symbols(self) -> list[dict[str, Any]]:
        payload = await self.client.fetch_symbols(self.cfg.venue)
        items = payload.get("symbols") or payload.get("data") or []
        out: list[dict[str, Any]] = []
        for item in items:
            if isinstance(item, dict):
                out.append(item)
            elif isinstance(item, str):
                out.append({"symbol": item, "name": item})
        return out

    async def candles(
        self,
        symbol: str,
        tf: int = 60,
        limit: int = 500,
        before: int | None = None,
        to: int | None = None,
    ) -> dict[str, Any]:
        payload = await self.client.fetch_candles(
            symbol, tf=tf, limit=limit, venue=self.cfg.venue, before=before
        )
        bars = []
        for bar in payload.get("candles", []) or []:
            bars.append(
                {
                    "time": int(bar["time"]),
                    "open": float(bar["open"]),
                    "high": float(bar["high"]),
                    "low": float(bar["low"]),
                    "close": float(bar["close"]),
                    "volume": float(bar.get("volume") or 0.0),
                    "complete": True,
                }
            )
        return {
            "provider": self.name,
            "symbol": symbol,
            "tf": tf,
            "candles": bars,
            "delayed_minutes": 0,
            "payout": None,
            "gaps": payload.get("gaps", {}) or {},
        }

    async def fetch_usage(self) -> dict[str, Any]:
        return await self.client.fetch_usage()

    async def payout(self, symbol: str) -> float | None:
        return await self.client.fetch_payout(symbol, venue=self.cfg.venue)


class OtcfeedProvider(Provider):
    """Провайдер OTCFeed: бесплатный тариф, задержка 15 минут, без потока."""

    name = PROVIDER_OTCFEED

    def __init__(self, cfg: Config) -> None:
        super().__init__(cfg)
        self.client = OtcfeedClient(
            cfg.otcfeed_api_key,
            base_url=cfg.otcfeed_base_url,
            timeout=cfg.request_timeout,
        )
        self._known_symbols: list[dict[str, Any]] | None = None

    async def start(self) -> None:
        await self.client.start()

    async def close(self) -> None:
        await self.client.close()

    async def symbols(self) -> list[dict[str, Any]]:
        if self._known_symbols is None:
            self._known_symbols = await self.client.fetch_symbols()
        return self._known_symbols

    async def candles(
        self,
        symbol: str,
        tf: int = 60,
        limit: int = 5000,
        before: int | None = None,
        to: int | None = None,
    ) -> dict[str, Any]:
        remote_tf = tf_to_remote(tf)
        remote_symbol = self.resolve(symbol)
        # OTCFeed листает историю назад параметром ``to``
        end_ts = to if to is not None else before
        payload = await self.client.fetch_candles(
            remote_symbol, tf=remote_tf, limit=limit, to_ts=end_ts
        )
        payload["candles"] = list(payload.get("candles", []))
        payload["local_symbol"] = symbol
        return payload

    async def fetch_usage(self) -> dict[str, Any]:
        return await self.client.fetch_usage()

    async def payout(self, symbol: str) -> float | None:
        """Выплата по символу из /v1/symbols (payout.value)."""
        try:
            items = await self.symbols()
        except OtcfeedError:
            return None
        remote = self.resolve(symbol)
        for item in items:
            if item.get("symbol") == remote:
                value = item.get("payout")
                return float(value) if isinstance(value, (int, float)) else None
        return None

    @property
    def delayed_minutes(self) -> int:
        return int(self.cfg.data_delay_min)


def build_provider(cfg: Config) -> Provider:
    """Собрать провайдера по конфигурации (``PROVIDER``)."""
    if cfg.provider == PROVIDER_OTCFEED:
        return OtcfeedProvider(cfg)
    return OTChartsProvider(cfg)


__all__ = [
    "BROKER_POCKETOPTION",
    "BROKER_QUOTEX",
    "OTChartsProvider",
    "OtcfeedProvider",
    "PROVIDER_OTCHARTS",
    "PROVIDER_OTCFEED",
    "Provider",
    "ProviderError",
    "build_provider",
    "resolve_symbol",
]
