"""Async client for the documented OTCharts REST + SSE API.

Only documented endpoints are used:
    GET /v1/venues
    GET /v1/symbols?venue=...
    GET /v1/candles?venue=..&symbol=..&tf=..&limit=..[&before=..]
    GET /v1/usage
    GET /v1/stream?venue=..&symbol=a,b

Auth: ``Authorization: Bearer $OTCHARTS_API_KEY``.
A custom User-Agent is mandatory: the CDN blocks the default urllib UA with
HTTP 403 / code 1010.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Iterable

import httpx

from .config import USER_AGENT
from .errors import ProviderError

log = logging.getLogger(__name__)


class OtChartsError(ProviderError):
    """Base class for OTCharts errors."""


class OtChartsAuthError(OtChartsError):
    """401/403 - missing or invalid key."""


class OtChartsNotFoundError(OtChartsError):
    """404 - unknown venue/symbol."""


class OtChartsRateLimitError(OtChartsError):
    """429 - quota exhausted or a stream slot is taken."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class OtChartsSuspendedError(OtChartsError):
    """402 - the plan does not include API access right now (free tier paused, plan not active)."""


class OtChartsPlanError(OtChartsError):
    """400/403 - the current plan does not open the requested feature."""


@dataclass
class StreamEvent:
    """One decoded SSE event."""

    event: str
    data: dict[str, Any] = field(default_factory=dict)
    raw: str = ""

    @property
    def kind(self) -> str:
        return self.event


class SSEParser:
    """Incremental parser for ``text/event-stream`` payloads.

    Handles ``event:``/``data:`` fields, multi-line data, comment lines
    (``: keep-alive``) and CRLF line endings.
    """

    def __init__(self) -> None:
        self._event: str | None = None
        self._data: list[str] = []
        self.comments = 0

    def feed_line(self, line: str) -> StreamEvent | None:
        line = line.rstrip("\r")
        if line == "":
            return self._flush()
        if line.startswith(":"):
            self.comments += 1
            return None
        if ":" in line:
            field_name, _, value = line.partition(":")
            if value.startswith(" "):
                value = value[1:]
        else:
            field_name, value = line, ""
        if field_name == "event":
            self._event = value
        elif field_name == "data":
            self._data.append(value)
        return None

    def _flush(self) -> StreamEvent | None:
        if self._event is None and not self._data:
            return None
        raw_data = "\n".join(self._data)
        event_name = self._event or "message"
        self._event = None
        self._data = []
        payload: Any = raw_data
        if raw_data:
            try:
                payload = json.loads(raw_data)
            except json.JSONDecodeError:
                payload = {"raw": raw_data}
        if not isinstance(payload, dict):
            payload = {"raw": payload}
        return StreamEvent(event=event_name, data=payload, raw=raw_data)

    def feed(self, chunk: str) -> list[StreamEvent]:
        """Feed a text chunk, returning complete events."""
        events: list[StreamEvent] = []
        for line in chunk.split("\n"):
            ev = self.feed_line(line)
            if ev is not None:
                events.append(ev)
        return events


class OtChartsClient:
    """Async OTCharts REST + SSE client."""

    def __init__(
        self,
        api_key: str | None,
        base_url: str = "https://otcharts.com",
        timeout: float = 20.0,
        stream_timeout: float = 90.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.stream_timeout = stream_timeout
        self._client = client
        self._owns_client = client is None

    # -- plumbing ---------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    async def __aenter__(self) -> "OtChartsClient":
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def start(self) -> None:
        """Открыть HTTP-клиент (можно вызвать повторно - безопасно)."""
        if self._client is None:
            self._client = httpx.AsyncClient(
                headers=self._headers(),
                timeout=httpx.Timeout(self.timeout, read=self.stream_timeout),
                follow_redirects=True,
            )

    async def close(self) -> None:
        """Закрыть HTTP-клиент, если он принадлежит этому объекту."""
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._client is None:
            raise OtChartsError("client is not started - use 'async with OtChartsClient(...)'")
        url = f"{self.base_url}{path}"
        try:
            resp = await self._client.get(url, params=params)
        except httpx.HTTPError as exc:
            raise OtChartsError(f"request to {url} failed: {exc}") from exc
        return self._decode(resp)

    @staticmethod
    def _decode(resp: httpx.Response) -> dict[str, Any]:
        status = resp.status_code
        text = resp.text
        if status == 200:
            try:
                data = resp.json()
            except ValueError as exc:
                raise OtChartsError(f"invalid JSON from {resp.url}: {text[:200]}") from exc
            return data if isinstance(data, dict) else {"data": data}
        snippet = text[:300].replace("\n", " ")
        if status in (401, 403):
            raise OtChartsAuthError(f"auth error {status} from {resp.url}: {snippet}")
        if status == 404:
            raise OtChartsNotFoundError(f"not found {status} from {resp.url}: {snippet}")
        if status == 429:
            retry_after = resp.headers.get("Retry-After")
            try:
                retry_after_val = float(retry_after) if retry_after else None
            except ValueError:
                retry_after_val = None
            raise OtChartsRateLimitError(f"rate limited 429 from {resp.url}: {snippet}", retry_after_val)
        if status == 400:
            raise OtChartsPlanError(f"bad request 400 from {resp.url}: {snippet}")
        if status == 402:
            raise OtChartsSuspendedError(f"HTTP 402 from {resp.url}: {snippet}")
        raise OtChartsError(f"HTTP {status} from {resp.url}: {snippet}")

    # -- REST -------------------------------------------------------------
    async def fetch_venues(self) -> dict[str, Any]:
        return await self._get("/v1/venues")

    async def fetch_symbols(self, venue: str = "otc") -> dict[str, Any]:
        return await self._get("/v1/symbols", {"venue": venue})

    async def fetch_candles(
        self,
        symbol: str,
        tf: int = 60,
        limit: int = 300,
        venue: str = "otc",
        before: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"venue": venue, "symbol": symbol, "tf": tf, "limit": limit}
        if before is not None:
            params["before"] = before
        return await self._get("/v1/candles", params)

    async def fetch_usage(self) -> dict[str, Any]:
        return await self._get("/v1/usage")

    async def fetch_payout(self, symbol: str, venue: str = "otc") -> float | None:
        """Выплата по инструменту (Lite). None - если данных нет или тариф не даёт.

        Эндпоинт может отсутствовать на Free - тогда честно возвращаем None
        (прибыльность не считаем).
        """
        try:
            payload = await self._get("/v1/instruments", {"venue": venue, "symbol": symbol})
        except OtChartsError:
            return None
        return parse_payout(payload)

    async def fetch_payouts(self, venue: str = "otc") -> dict[str, float]:
        """Выплаты по всем инструментам (пустой словарь, если данных нет)."""
        try:
            payload = await self._get("/v1/instruments", {"venue": venue})
        except OtChartsError:
            return {}
        return parse_payouts(payload)


    # -- SSE --------------------------------------------------------------
    async def stream(
        self,
        symbols: Iterable[str],
        venue: str = "otc",
        max_events: int | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Yield decoded SSE events from /v1/stream.

        ``max_events`` stops the iteration (used by tests and by the
        reconnect logic).
        """
        if self._client is None:
            raise OtChartsError("client is not started - use 'async with OtChartsClient(...)'")
        symbol_param = ",".join(symbols)
        url = f"{self.base_url}/v1/stream"
        params = {"venue": venue, "symbol": symbol_param}
        parser = SSEParser()
        count = 0
        async with self._client.stream("GET", url, params=params, headers={"Accept": "text/event-stream"}) as resp:
            if resp.status_code != 200:
                body = (await resp.aread()).decode("utf-8", "replace")[:300]
                raise self._decode(httpx.Response(resp.status_code, text=body, request=resp.request))
            async for chunk in resp.aiter_text():
                for event in parser.feed(chunk):
                    count += 1
                    yield event
                    if max_events is not None and count >= max_events:
                        return

    async def stream_with_reconnect(
        self,
        symbols: Iterable[str],
        venue: str = "otc",
        on_reconnect=None,
        max_attempts: int | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """stream() plus exponential backoff + jitter on failure.

        ``on_reconnect(attempt, delay, error)`` is an optional callback.
        """
        attempt = 0
        backoff_base = 1.0
        backoff_max = 60.0
        while True:
            try:
                async for event in self.stream(symbols, venue=venue):
                    attempt = 0
                    yield event
                # clean end of stream -> treat as a drop
                raise OtChartsError("stream closed by server")
            except asyncio.CancelledError:
                raise
            except OtChartsRateLimitError as exc:
                delay = exc.retry_after if exc.retry_after is not None else backoff_max
                attempt += 1
                if on_reconnect:
                    on_reconnect(attempt, delay, exc)
                log.warning("stream rate limited, sleeping %.1fs: %s", delay, exc)
                await asyncio.sleep(delay)
            except (OtChartsError, httpx.HTTPError) as exc:
                attempt += 1
                if max_attempts is not None and attempt > max_attempts:
                    raise
                delay = min(backoff_max, backoff_base * (2 ** (attempt - 1)))
                delay += random.uniform(0, min(1.0, delay / 2))
                if on_reconnect:
                    on_reconnect(attempt, delay, exc)
                log.warning("stream error, reconnect in %.1fs (attempt %d): %s", delay, attempt, exc)
                await asyncio.sleep(delay)


def parse_payout(payload: Any) -> float | None:
    """Найти payout (в процентах) в ответе API."""
    if isinstance(payload, (int, float)):
        return float(payload)
    if not isinstance(payload, dict):
        return None
    for key in ("payout", "payout_percent", "payoutPercentage", "reward"):
        value = payload.get(key)
        if isinstance(value, (int, float)):
            return float(value)
    for key in ("data", "instrument", "result", "instruments"):
        nested = payload.get(key)
        if isinstance(nested, (dict, list)):
            found = parse_payout(nested)
            if found is not None:
                return found
    return None


def parse_payouts(payload: Any) -> dict[str, float]:
    """Разобрать карту payout по инструментам."""
    out: dict[str, float] = {}
    if not isinstance(payload, dict):
        return out
    for key in ("data", "instruments", "result", "items"):
        nested = payload.get(key)
        if isinstance(nested, list):
            for item in nested:
                if not isinstance(item, dict):
                    continue
                symbol = item.get("symbol") or item.get("name")
                value = parse_payout(item)
                if symbol and value is not None:
                    out[str(symbol)] = value
            if out:
                return out
        if isinstance(nested, dict):
            for symbol, value in nested.items():
                number = parse_payout(value)
                if number is not None:
                    out[str(symbol)] = number
            if out:
                return out
    return out
