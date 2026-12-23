"""Async client for the documented OTCFeed REST API (https://otcfeed.com).

Используются только документированные эндпоинты:

    GET /v1/symbols
    GET /v1/candles?symbol=&tf=&limit=&from=&to=
    GET /v1/overview
    GET /v1/health

Авторизация: ``Authorization: Bearer $OTCFEED_API_KEY`` (ключ вида ``otcf_...``).

Тарифы (по документации провайдера):

* Free  $0  - данные с задержкой 15 минут, 3 дня истории, 60 req/min,
  50 req/сутки (сброс в 00:00 UTC), живой поток (/v1/stream) недоступен;
* Starter $19 - live + stream, 30 дней истории;
* Pro $49 - 365 дней, 300 req/min;
* Business $149.

Клиент ничего не покупает и не регистрирует - только читает данные.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Iterable

import httpx

from .errors import ProviderError

log = logging.getLogger(__name__)

BASE_URL = "https://otcfeed.com"

#: Внутренний таймфрейм (секунды) -> обозначение OTCFeed.
TF_MAP: dict[int, str] = {
    60: "1m",
    300: "5m",
    900: "15m",
    1800: "30m",
    3600: "1h",
    14400: "4h",
    86400: "1d",
}

#: Обратное отображение (для разбора ответов API).
TF_REVERSE: dict[str, int] = {v: k for k, v in TF_MAP.items()}

#: Задержка данных на бесплатном тарифе (минуты).
FREE_DELAY_MIN = 15

#: Дневной лимит запросов на Free (подтверждено по /pricing и /docs 2026-12:
#: 50 запросов в сутки на ключ, сброс в 00:00 UTC; раньше в документации
#: фигурировало 2000 - провайдер урезал лимит).
FREE_DAILY_LIMIT = 50

#: Лимит запросов в минуту на Free.
FREE_MINUTE_LIMIT = 60

#: Сколько баров отдаёт публичный preview-уровень (без ключа) за запрос.
PREVIEW_BAR_LIMIT = 120

#: Режим источника: запрос с ключом аккаунта.
MODE_KEY = "key"

#: Режим источника: публичный preview-уровень провайдера (без ключа).
MODE_PREVIEW = "preview"


class OtcfeedError(ProviderError):
    """Базовая ошибка OTCFeed."""


class OtcfeedAuthError(OtcfeedError):
    """401/403 - ключ отсутствует или недействителен."""


class OtcfeedDailyLimitError(OtcfeedError):
    """403 «daily chart limit» - аккаунт исчерпал дневной лимит графиков."""


class OtcfeedNotFoundError(OtcfeedError):
    """404 - неизвестный символ или таймфрейм."""


class OtcfeedRateLimitError(OtcfeedError):
    """429 - превышен лимит запросов (в минуту или за сутки)."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class OtcfeedDailyRequestLimitError(OtcfeedRateLimitError):
    """429 «daily limit reached» - дневной лимит запросов ключа исчерпан.

    Сбрасывается только в 00:00 UTC: ключ считается исчерпанным до сброса,
    сбор уходит на следующий аккаунт, а при исчерпании всех - в preview.
    Наследуется от OtcfeedRateLimitError, чтобы старые обработчики 429
    продолжали работать.
    """

    daily = True


class OtcfeedPlanError(OtcfeedError):
    """400 - тариф не открывает запрошенную возможность (например, поток)."""


class OtcfeedServerError(OtcfeedError):
    """5xx - ошибка на стороне провайдера, запрос можно повторить."""


def tf_to_remote(tf: int) -> str:
    """Внутренний ТФ (секунды) -> обозначение OTCFeed.

    OTCFeed отдаёт только 1m/5m/15m/30m/1h/4h/1d. M2 и M3 собираются
    локально из минутных баров.
    """
    if tf in TF_MAP:
        return TF_MAP[tf]
    raise OtcfeedError(
        f"таймфрейм {tf}с не поддерживается OTCFeed (доступны: {', '.join(TF_MAP.values())})"
    )


def tf_to_local(tf: str | int | None) -> int | None:
    """Обозначение OTCFeed -> внутренний ТФ в секундах."""
    if tf is None:
        return None
    if isinstance(tf, int):
        return tf
    return TF_REVERSE.get(str(tf).strip().lower())


def normalise_symbols(payload: Any) -> list[dict[str, Any]]:
    """Разобрать ответ ``/v1/symbols`` в список словарей.

    Каждый словарь: symbol, name, market, broker, broker_name, live,
    first, last, payout (проценты или None).
    """
    items: Iterable[Any]
    if isinstance(payload, dict):
        raw = payload.get("symbols")
        if not isinstance(raw, list):
            for key in ("data", "items", "result"):
                value = payload.get(key)
                if isinstance(value, list):
                    raw = value
                    break
            else:
                raw = []
        items = raw
    elif isinstance(payload, list):
        items = payload
    else:
        items = []

    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        symbol = item.get("symbol") or item.get("name")
        if not symbol:
            continue
        payout = item.get("payout")
        if isinstance(payout, dict):
            value = payout.get("value")
            payout = float(value) if isinstance(value, (int, float)) else None
        elif isinstance(payout, (int, float)):
            payout = float(payout)
        else:
            payout = None
        out.append(
            {
                "symbol": str(symbol),
                "name": str(item.get("name") or symbol),
                "market": item.get("market"),
                "broker": item.get("broker"),
                "broker_name": item.get("broker_name"),
                "live": bool(item.get("live", False)),
                "first": item.get("first"),
                "last": item.get("last"),
                "payout": payout,
            }
        )
    return out


def normalise_candles(payload: Any) -> list[dict[str, Any]]:
    """Разобрать ответ ``/v1/candles`` в список баров.

    ``time`` - Unix UTC (начало бара), ``complete=False`` - бар ещё
    формируется. Пропущенные минуты провайдер НЕ заполняет.
    """
    if not isinstance(payload, dict):
        return []
    raw = payload.get("candles")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for bar in raw:
        if not isinstance(bar, dict):
            continue
        try:
            out.append(
                {
                    "time": int(bar["time"]),
                    "open": float(bar["open"]),
                    "high": float(bar["high"]),
                    "low": float(bar["low"]),
                    "close": float(bar["close"]),
                    "volume": float(bar.get("volume") or 0.0),
                    "complete": bool(bar.get("complete", True)),
                }
            )
        except (KeyError, TypeError, ValueError):
            continue
    out.sort(key=lambda b: b["time"])
    return out


class OtcfeedClient:
    """Клиент OTCFeed (async httpx)."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str = BASE_URL,
        timeout: float = 20.0,
        user_agent: str = "pocket-otc-bot/0.2 (OTCFeed API client)",
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.user_agent = user_agent
        self._client: httpx.AsyncClient | None = None
        # Локальный учёт расхода: провайдер не отдаёт публичный счётчик,
        # поэтому считаем запросы сами (полезно для диагностики).
        self.requests_made = 0
        self.request_times: list[float] = []

    # -- жизненный цикл --------------------------------------------------
    async def __aenter__(self) -> "OtcfeedClient":
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def start(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=self.timeout,
                headers={"User-Agent": self.user_agent, "Accept": "application/json"},
            )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # -- HTTP -------------------------------------------------------------
    def _headers(self, auth: bool) -> dict[str, str]:
        headers = {"User-Agent": self.user_agent, "Accept": "application/json"}
        if auth and self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    async def _get(
        self, path: str, params: dict[str, Any] | None = None, auth: bool = True
    ) -> dict[str, Any]:
        if self._client is None:
            await self.start()
        assert self._client is not None
        url = f"{self.base_url}{path}"
        try:
            resp = await self._client.get(url, params=params, headers=self._headers(auth))
        except httpx.HTTPError as exc:
            raise OtcfeedError(f"request to {url} failed: {exc}") from exc
        self.requests_made += 1
        self.request_times.append(time.time())
        return self._decode(resp)

    @staticmethod
    def _decode(resp: httpx.Response) -> dict[str, Any]:
        status = resp.status_code
        text = resp.text
        if status == 200:
            try:
                data = resp.json()
            except ValueError as exc:
                raise OtcfeedError(f"invalid JSON from {resp.url}: {text[:200]}") from exc
            if isinstance(data, dict):
                if data.get("ok") is False:
                    message = data.get("error") or data.get("message") or "unknown error"
                    raise OtcfeedError(f"OTCFeed error: {message}")
                return data
            return {"data": data}
        snippet = text[:300].replace("\n", " ")
        if status in (401, 403):
            low = snippet.lower()
            limit_markers = ("chart", "limit", "symbol", "a day", "per day")
            if (
                ("daily" in low or "a day" in low or "per day" in low)
                and any(m in low for m in limit_markers)
            ):
                raise OtcfeedDailyLimitError(
                    f"daily chart limit 403 from {resp.url}: {snippet}"
                )
            raise OtcfeedAuthError(f"auth error {status} from {resp.url}: {snippet}")
        if status == 404:
            raise OtcfeedNotFoundError(f"not found {status} from {resp.url}: {snippet}")
        if status == 429:
            retry_after = resp.headers.get("Retry-After")
            try:
                retry_after_val = float(retry_after) if retry_after else None
            except ValueError:
                retry_after_val = None
            low = snippet.lower()
            daily_markers = (
                "daily",
                "per day",
                "a day",
                "day limit",
                "requests a day",
                "00:00 utc",
                "quota",
            )
            is_daily = any(marker in low for marker in daily_markers) or (
                retry_after_val is not None and retry_after_val >= 3600
            )
            if is_daily:
                raise OtcfeedDailyRequestLimitError(
                    f"daily request limit 429 from {resp.url}: {snippet}", retry_after_val
                )
            raise OtcfeedRateLimitError(
                f"rate limited 429 from {resp.url}: {snippet}", retry_after_val
            )
        if status == 400:
            raise OtcfeedPlanError(f"bad request 400 from {resp.url}: {snippet}")
        if status >= 500:
            raise OtcfeedServerError(f"HTTP {status} from {resp.url}: {snippet}")
        raise OtcfeedError(f"HTTP {status} from {resp.url}: {snippet}")

    # -- эндпоинты --------------------------------------------------------
    async def fetch_symbols(self) -> list[dict[str, Any]]:
        """Список инструментов OTCFeed (265 символов, все брокеры)."""
        payload = await self._get("/v1/symbols")
        return normalise_symbols(payload)

    async def fetch_candles(
        self,
        symbol: str,
        tf: str = "1m",
        limit: int = 5000,
        from_ts: int | None = None,
        to_ts: int | None = None,
    ) -> dict[str, Any]:
        """Бары по инструменту. ``from_ts``/``to_ts`` - Unix UTC."""
        params: dict[str, Any] = {"symbol": symbol, "tf": tf, "limit": max(1, min(5000, limit))}
        if from_ts is not None:
            params["from"] = int(from_ts)
        if to_ts is not None:
            params["to"] = int(to_ts)
        payload = await self._get("/v1/candles", params)
        candles = normalise_candles(payload)
        payout = payload.get("payout")
        if not isinstance(payout, (int, float)):
            payout = None
        return {
            "provider": "otcfeed",
            "symbol": symbol,
            "tf": tf,
            "mode": MODE_KEY,
            "candles": candles,
            "delayed_minutes": payload.get("delayed_minutes", FREE_DELAY_MIN),
            "payout": float(payout) if payout is not None else None,
            "tier": payload.get("tier"),
            "crowd": payload.get("crowd"),
            "login_required": bool(payload.get("login_required", False)),
        }

    async def fetch_preview_candles(
        self,
        symbol: str,
        tf: str = "1m",
        limit: int = PREVIEW_BAR_LIMIT,
        from_ts: int | None = None,
        to_ts: int | None = None,
    ) -> dict[str, Any]:
        """Бары с публичного preview-уровня провайдера (без ключа).

        Это штатный демо-уровень OTCFeed: запрос уходит БЕЗ заголовка
        ``Authorization``, авторизация не обходится. Провайдер отдаёт
        ровно 120 баров, задержка та же (15 минут), выплат нет, дневного
        лимита графиков нет - только rate limit.
        """
        params: dict[str, Any] = {
            "symbol": symbol,
            "tf": tf,
            "limit": max(1, min(PREVIEW_BAR_LIMIT, limit)),
        }
        if from_ts is not None:
            params["from"] = int(from_ts)
        if to_ts is not None:
            params["to"] = int(to_ts)
        payload = await self._get("/v1/candles", params, auth=False)
        candles = normalise_candles(payload)
        return {
            "provider": "otcfeed",
            "symbol": symbol,
            "tf": tf,
            "mode": MODE_PREVIEW,
            "candles": candles,
            "delayed_minutes": payload.get("delayed_minutes", FREE_DELAY_MIN),
            "payout": None,
            "tier": payload.get("tier") or MODE_PREVIEW,
            "crowd": payload.get("crowd"),
            "login_required": bool(payload.get("login_required", True)),
        }

    async def fetch_overview(self) -> dict[str, Any]:
        """Обзор рынка (цены с задержкой 15 минут). Ключ не требуется."""
        return await self._get("/v1/overview", auth=False)

    async def fetch_health(self) -> dict[str, Any]:
        """Состояние фида провайдера. Ключ не требуется."""
        return await self._get("/v1/health", auth=False)

    # -- локальный учёт квоты --------------------------------------------
    def usage(self) -> dict[str, Any]:
        """Локальная статистика расхода запросов (счётчика у API нет)."""
        now = time.time()
        per_minute = len([t for t in self.request_times if now - t < 60])
        return {
            "plan": "free",
            "requests": {
                "used": self.requests_made,
                "quota": FREE_DAILY_LIMIT,
                "remaining": max(0, FREE_DAILY_LIMIT - self.requests_made),
                "per_minute": per_minute,
            },
            "delayed_minutes": FREE_DELAY_MIN,
        }

    async def fetch_usage(self) -> dict[str, Any]:
        """Совместимость с провайдером OTCharts (ключ не тратится)."""
        return self.usage()
