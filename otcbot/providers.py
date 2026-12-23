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

from .accounts import MODE_KEY, MODE_PREVIEW, AccountPool
from .config import Config
from .errors import ProviderError
from .otcharts import OtChartsClient, OtChartsError
from .otcfeed import (
    OtcfeedClient,
    OtcfeedDailyLimitError,
    OtcfeedDailyRequestLimitError,
    OtcfeedError,
    OtcfeedRateLimitError,
    tf_to_remote,
)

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
    """Провайдер OTCFeed: бесплатный тариф, задержка 15 минут, без потока.

    Поддерживает несколько аккаунтов OTCFeed: у каждого свой дневной лимит
    графиков (5 пар) и свой счётчик запросов. Пул аккаунтов распределяет
    пары по кругу, а при HTTP 403 «daily chart limit» сбор переключается
    на следующий аккаунт.
    """

    name = PROVIDER_OTCFEED

    def __init__(self, cfg: Config) -> None:
        super().__init__(cfg)
        keys = list(cfg.otcfeed_keys)
        if not keys and cfg.otcfeed_api_key:
            keys = [cfg.otcfeed_api_key]
        self._keys = keys
        self._clients: list[OtcfeedClient] = [
            OtcfeedClient(
                key,
                base_url=cfg.otcfeed_base_url,
                timeout=cfg.request_timeout,
            )
            for key in keys
            if key
        ]
        self._override: OtcfeedClient | None = None
        # Публичный preview-уровень провайдера: запрос без ключа.
        self._preview_client = OtcfeedClient(
            None,
            base_url=cfg.otcfeed_base_url,
            timeout=cfg.request_timeout,
        )
        self.pool = AccountPool(
            # Без ключей оставляем один условный слот - чтобы работал
            # подменённый клиент (тесты, одиночный аккаунт).
            keys or ["_"],
            charts_limit=cfg.otcfeed_charts_per_account,
            requests_limit=cfg.otcfeed_daily_request_limit,
            reserve_ratio=cfg.otcfeed_request_reserve_ratio,
        )
        self._known_symbols: list[dict[str, Any]] | None = None

    # -- совместимый доступ к клиенту первого аккаунта -------------------
    @property
    def client(self) -> OtcfeedClient | None:
        """Клиент первого аккаунта (старые тесты подменяют его)."""
        if self._override is not None:
            return self._override
        return self._clients[0] if self._clients else None

    @client.setter
    def client(self, value: OtcfeedClient) -> None:
        self._override = value

    def _client_for(self, index: int) -> OtcfeedClient | None:
        if index == 0 and self._override is not None:
            return self._override
        if 0 <= index < len(self._clients):
            return self._clients[index]
        return self._override

    async def start(self) -> None:
        for client in self._clients:
            await client.start()

    async def close(self) -> None:
        for client in self._clients:
            await client.close()

    # -- состояние пула (сохраняется в SQLite) ---------------------------
    def pool_state(self) -> dict[str, Any]:
        return self.pool.save()

    def restore_pool_state(self, data: Any) -> bool:
        return self.pool.load(data)

    async def symbols(self) -> list[dict[str, Any]]:
        if self._known_symbols is None:
            client = self.client
            if client is None:
                return []
            self._known_symbols = await client.fetch_symbols()
        return self._known_symbols

    # -- режим источника (key / preview) ---------------------------------
    def mode_of(self, symbol: str) -> str:
        """Режим источника для пары: "key" или "preview"."""
        return self.pool.mode_of(symbol)

    def set_mode(self, symbol: str, mode: str) -> None:
        """Переключить режим источника для пары (сохраняется в базе)."""
        self.pool.set_mode(symbol, mode)

    def modes_map(self) -> dict[str, str]:
        return self.pool.modes_map()

    def _switch_to_preview(self, symbol: str) -> None:
        """Перевести пару на публичный preview-уровень (без ключа)."""
        if not getattr(self.cfg, "otcfeed_preview", True):
            return
        if self.pool.mode_of(symbol) == MODE_PREVIEW:
            return
        self.pool.set_mode(symbol, MODE_PREVIEW)
        log.warning(
            "OTCFeed: %s переведён в режим preview - дневной лимит OTCFeed "
            "исчерпан, берём публичные данные (120 баров, задержка 15 мин)",
            symbol,
        )

    def all_accounts_exhausted(self) -> bool:
        """Ни у одного аккаунта не осталось дневного запаса запросов."""
        total = self.pool.count
        if total <= 0:
            return False
        return all(not self.pool.has_capacity(i) for i in range(total))

    def switch_all_to_preview(self) -> list[str]:
        """Перевести все пары в режим key на preview (ключи кончились)."""
        if not getattr(self.cfg, "otcfeed_preview", True):
            return []
        switched: list[str] = []
        for symbol in self.cfg.symbols:
            if self.pool.mode_of(symbol) != MODE_PREVIEW:
                self._switch_to_preview(symbol)
                switched.append(symbol)
        return switched

    def maybe_restore_key(self, symbol: str) -> bool:
        """Вернуть пару в режим key, если слот аккаунта освободился.

        Слоты аккаунтов освобождаются при сбросе суток (00:00 UTC) -
        тогда дневной лимит графиков у провайдера снова доступен.
        """
        if self.pool.mode_of(symbol) != MODE_PREVIEW:
            return False
        # Возврат к ключам возможен, когда дневной лимит у провайдера снова
        # доступен: слоты аккаунтов освобождаются при сбросе суток (00:00 UTC).
        if self.pool.exhausted_accounts() > 0:
            return False
        if not self.pool.has_free_slot():
            return False
        self.pool.set_mode(symbol, MODE_KEY)
        log.info("OTCFeed: %s возвращается в режим key (освободился слот)", symbol)
        return True

    async def preview_candles(
        self,
        symbol: str,
        tf: int = 60,
        limit: int = 120,
    ) -> dict[str, Any]:
        """Бары с публичного preview-уровня (без ключа, 120 баров)."""
        remote_tf = tf_to_remote(tf)
        if remote_tf not in ("1m", "5m"):
            raise OtcfeedError(
                "OTCFeed preview: доступны только таймфреймы 1m и 5m"
            )
        payload = await self._preview_client.fetch_preview_candles(
            self.resolve(symbol), tf=remote_tf, limit=limit
        )
        payload["candles"] = list(payload.get("candles", []))
        payload["local_symbol"] = symbol
        payload["mode"] = MODE_PREVIEW
        return payload

    async def candles(
        self,
        symbol: str,
        tf: int = 60,
        limit: int = 5000,
        before: int | None = None,
        to: int | None = None,
    ) -> dict[str, Any]:
        if self.pool.mode_of(symbol) == MODE_PREVIEW:
            if not self.maybe_restore_key(symbol):
                # Пара переведена на публичный preview-уровень провайдера.
                return await self.preview_candles(symbol, tf=tf, limit=min(limit, 120))
        remote_tf = tf_to_remote(tf)
        remote_symbol = self.resolve(symbol)
        # OTCFeed листает историю назад параметром ``to``
        end_ts = to if to is not None else before
        index = self.pool.pick_account(symbol)
        if index is None:
            # Все аккаунты упёрлись в дневной лимит графиков.
            # Переводим пару на публичный preview-уровень провайдера.
            self._switch_to_preview(symbol)
            raise OtcfeedDailyLimitError(
                "OTCFeed: все аккаунты исчерпали дневной лимит (графики или запросы)"
            )
        tried: set[int] = set()
        last_error: Exception | None = None
        while True:
            tried.add(index)
            client = self._client_for(index)
            if client is None:
                raise OtcfeedError("OTCFeed: нет клиента для аккаунта")
            try:
                payload = await client.fetch_candles(
                    remote_symbol, tf=remote_tf, limit=limit, to_ts=end_ts
                )
            except (OtcfeedDailyLimitError, OtcfeedDailyRequestLimitError) as exc:
                # Аккаунт исчерпал дневной лимит (графиков или запросов) -
                # помечаем его исчерпанным до 00:00 UTC и идём к следующему.
                self.pool.note_request(index)
                self.pool.mark_exhausted(index)
                last_error = exc
                log.warning(
                    "OTCFeed: аккаунт #%d исчерпан (%s) - переключаюсь на следующий",
                    index,
                    str(exc)[:160],
                )
                nxt = self._next_account(index, tried)
                if nxt is None:
                    # Ключи кончились - переходим на preview для этой пары.
                    self._switch_to_preview(symbol)
                    if isinstance(exc, OtcfeedDailyRequestLimitError):
                        raise OtcfeedDailyLimitError(
                            f"OTCFeed: все аккаунты исчерпали дневной лимит запросов ({exc})"
                        ) from exc
                    raise
                index = nxt
                continue
            except OtcfeedRateLimitError:
                # Минутный лимит (429 без признаков суточного): запрос учтён,
                # ошибку пробрасываем - коллектор выждет Retry-After.
                self.pool.note_request(index)
                raise
            self.pool.note_request(index)
            self.pool.open_chart(index, symbol)
            self.pool.rotate_cursor(index)
            payload["candles"] = list(payload.get("candles", []))
            payload["local_symbol"] = symbol
            return payload

    def _next_account(self, index: int, tried: set[int]) -> int | None:
        """Следующий аккаунт, у которого ещё есть дневной запас запросов."""
        total = self.pool.count
        for offset in range(1, total + 1):
            nxt = (index + offset) % total
            if nxt in tried:
                continue
            if not self.pool.has_capacity(nxt):
                continue
            return nxt
        return None

    async def fetch_usage(self) -> dict[str, Any]:
        client = self.client
        if client is None:
            return {}
        return await client.fetch_usage()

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
                if isinstance(value, (int, float)):
                    return float(value)
                if isinstance(value, dict) and isinstance(value.get("value"), (int, float)):
                    return float(value["value"])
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
