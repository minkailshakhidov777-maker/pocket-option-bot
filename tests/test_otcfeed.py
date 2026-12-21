"""Тесты поддержки провайдера OTCFeed (без сети, все ответы - моки)."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from otcbot.candles import CandleAggregator, pseudo_ticks_from_bars
from otcbot.collector import Collector
from otcbot.config import PROVIDER_OTCHARTS, PROVIDER_OTCFEED, Config, load_config
from otcbot.otcfeed import (
    OtcfeedAuthError,
    OtcfeedClient,
    OtcfeedError,
    OtcfeedNotFoundError,
    OtcfeedRateLimitError,
    OtcfeedServerError,
    normalise_candles,
    tf_to_remote,
)
from otcbot.providers import (
    OTChartsProvider,
    OtcfeedProvider,
    build_provider,
    resolve_symbol,
)
from otcbot.quota import DailyQuota
from otcbot.tg_ui import UserState, render_signal, render_start, render_status_card


# -- символы ---------------------------------------------------------------
def test_resolve_symbol_pocketoption():
    assert resolve_symbol(PROVIDER_OTCFEED, "pocketoption", "EURUSD_otc") == "po.EURUSD_otc"
    assert resolve_symbol(PROVIDER_OTCFEED, "pocketoption", "po.EURUSD_otc") == "po.EURUSD_otc"


def test_resolve_symbol_quotex():
    assert resolve_symbol(PROVIDER_OTCFEED, "quotex", "EURUSD_otc") == "EURUSD_otc"
    assert resolve_symbol(PROVIDER_OTCFEED, "quotex", "po.EURUSD_otc") == "EURUSD_otc"


def test_resolve_symbol_otcharts_unchanged():
    assert resolve_symbol(PROVIDER_OTCHARTS, "pocketoption", "EURUSD_otc") == "EURUSD_otc"


def test_resolve_symbol_unknown_broker():
    with pytest.raises(ValueError):
        resolve_symbol(PROVIDER_OTCFEED, "binance", "EURUSD_otc")


# -- сборка провайдера ----------------------------------------------------
def test_build_provider_by_env(monkeypatch):
    monkeypatch.delenv("PROVIDER", raising=False)
    cfg = load_config()
    assert cfg.provider == PROVIDER_OTCHARTS
    assert isinstance(build_provider(cfg), OTChartsProvider)

    monkeypatch.setenv("PROVIDER", "otcfeed")
    monkeypatch.setenv("OTCFEED_API_KEY", "otcf_test")
    cfg = load_config()
    assert cfg.provider == PROVIDER_OTCFEED
    assert isinstance(build_provider(cfg), OtcfeedProvider)
    assert cfg.has_api_key is True


def test_otcfeed_only_supports_its_own_timeframes():
    assert tf_to_remote(60) == "1m"
    assert tf_to_remote(300) == "5m"
    with pytest.raises(OtcfeedError):
        tf_to_remote(120)  # M2 собирается локально из 1m
    with pytest.raises(OtcfeedError):
        tf_to_remote(180)  # M3 тоже


# -- агрегация M2/M3 из минутных баров --------------------------------------
def _bars_1m(start: int, count: int) -> list[dict]:
    bars = []
    for i in range(count):
        price = 1.1000 + i * 0.0001
        bars.append(
            {
                "time": start + i * 60,
                "open": price,
                "high": price + 0.0002,
                "low": price - 0.0002,
                "close": price + 0.0001,
                "complete": True,
            }
        )
    return bars


def test_aggregate_m2_m3_from_1m_bars_utc_aligned():
    start = 360 * 4722222  # кратно 60/120/180 - границы UTC
    bars = _bars_1m(start, 8)
    agg = CandleAggregator([120, 180])
    closed: list = []
    for ts, price in pseudo_ticks_from_bars(bars):
        closed.extend(agg.add_tick("EURUSD_otc", ts, price).closed_candles)
    closed.extend(agg.flush())

    m2 = sorted([c for c in closed if c.tf == 120], key=lambda c: c.time)
    m3 = sorted([c for c in closed if c.tf == 180], key=lambda c: c.time)

    assert [c.time for c in m2] == [start, start + 120, start + 240, start + 360]
    assert all(c.time % 120 == 0 for c in m2)
    assert [c.time for c in m3] == [start, start + 180, start + 360]
    assert all(c.time % 180 == 0 for c in m3)

    # OHLC M2 = агрегация двух минутных баров
    first = bars[0]
    second = bars[1]
    assert m2[0].open == pytest.approx(first["open"])
    assert m2[0].close == pytest.approx(second["close"])
    assert m2[0].high == pytest.approx(max(first["high"], second["high"]))
    assert m2[0].low == pytest.approx(min(first["low"], second["low"]))
    assert m2[0].closed is True


# -- дневной лимит --------------------------------------------------------
class _MemStorage:
    def __init__(self) -> None:
        self.meta: dict[str, str] = {}

    async def get_meta(self, key: str):
        return self.meta.get(key)

    async def set_meta(self, key: str, value: str) -> None:
        self.meta[key] = value


def test_daily_quota_pauses_at_90_percent():
    q = DailyQuota(_MemStorage(), daily_limit=2000)
    q.note_request(1799)
    paused, note = q.check()
    assert paused is False
    assert "экономим запросы" in note

    q.note_request(1)
    paused, note = q.check()
    assert paused is True
    assert "90%" in note
    assert "1800" in note


@pytest.mark.asyncio
async def test_daily_quota_restores_from_storage():
    storage = _MemStorage()
    q = DailyQuota(storage, daily_limit=2000)
    q.note_request(500)
    await q._persist()

    restored = DailyQuota(storage, daily_limit=2000)
    used = await restored.restore()
    assert used == 500
    assert restored.remaining == 1500


def test_daily_quota_rollover_resets_counter():
    q = DailyQuota(_MemStorage(), daily_limit=2000)
    q.note_request(1999)
    q.rollover(now=time.time() + 86400)
    assert q.used == 0
    paused, _ = q.check()
    assert paused is False


@pytest.mark.asyncio
async def test_daily_quota_acquire_counts_requests():
    storage = _MemStorage()
    q = DailyQuota(storage, daily_limit=2000)
    await q.acquire()
    await q.acquire()
    assert q.used == 2
    assert storage.meta["otcfeed_quota_used"] == "2"


# -- ошибки API ------------------------------------------------------------
def _client_with(handler) -> OtcfeedClient:
    client = OtcfeedClient("otcf_test", base_url="https://otcfeed.test")
    client._client = httpx.AsyncClient(
        base_url="https://otcfeed.test",
        transport=httpx.MockTransport(handler),
    )
    return client


@pytest.mark.asyncio
async def test_rate_limit_429_retry_after():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "42"}, json={"ok": False, "error": "slow"})

    client = _client_with(handler)
    with pytest.raises(OtcfeedRateLimitError) as exc:
        await client.fetch_candles("po.EURUSD_otc", tf="1m", limit=10)
    assert exc.value.retry_after == 42.0
    await client.close()


@pytest.mark.asyncio
async def test_auth_and_not_found_and_server_errors():
    client = _client_with(lambda r: httpx.Response(401, json={"ok": False, "error": "no key"}))
    with pytest.raises(OtcfeedAuthError):
        await client.fetch_symbols()
    await client.close()

    client = _client_with(lambda r: httpx.Response(404, json={"ok": False, "error": "nope"}))
    with pytest.raises(OtcfeedNotFoundError):
        await client.fetch_symbols()
    await client.close()

    client = _client_with(lambda r: httpx.Response(503, text="boom"))
    with pytest.raises(OtcfeedServerError):
        await client.fetch_symbols()
    await client.close()


@pytest.mark.asyncio
async def test_provider_maps_symbol_and_to_param():
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "ok": True,
                "symbol": "po.EURUSD_otc",
                "tf": "1m",
                "delayed_minutes": 15,
                "candles": [
                    {
                        "time": 1700000100,
                        "open": 1.1,
                        "high": 1.2,
                        "low": 1.0,
                        "close": 1.15,
                        "complete": True,
                    }
                ],
            },
        )

    cfg = Config(api_key="x", provider=PROVIDER_OTCFEED, broker="pocketoption")
    provider = OtcfeedProvider(cfg)
    provider.client = _client_with(handler)
    payload = await provider.candles("EURUSD_otc", tf=60, limit=100, to=1700000000)
    assert seen["symbol"] == "po.EURUSD_otc"
    assert seen["tf"] == "1m"
    assert seen["to"] == "1700000000"
    assert payload["candles"][0]["close"] == 1.15
    assert payload["delayed_minutes"] == 15
    await provider.close()


def test_normalise_candles_keeps_incomplete_flag():
    payload = {
        "candles": [
            {"time": 1700000100, "open": 1, "high": 2, "low": 0.5, "close": 1.5, "complete": False},
            {"time": 1700000160, "open": 1, "high": 2, "low": 0.5, "close": 1.5},
        ]
    }
    candles = normalise_candles(payload)
    assert candles[0]["complete"] is False
    assert candles[1]["complete"] is True


# -- честная пометка задержки ----------------------------------------------
def _signal(data_source: str = "otcfeed_poll"):
    class _S:
        pass

    s = _S()
    s.direction = "BUY"
    s.score = 80.0
    s.strength_label = "сильный"
    s.timeframe = 300
    s.expiry_ts = int(time.time()) + 900
    s.entry_ts = int(time.time())
    s.pair = "EURUSD_otc"
    s.data_source = data_source
    s.data_age_sec = 900.0
    s.latency_ms = 120.0
    s.quote_age_ms = 900000.0
    s.reasons = ["EMA сходится"]
    return s


def _cfg_otcfeed() -> Config:
    return Config(api_key="x", provider=PROVIDER_OTCFEED, broker="pocketoption")


def test_signal_text_marks_delay():
    cfg = _cfg_otcfeed()
    text = render_signal(_signal(), cfg)
    assert "OTCFeed" in text
    assert "15 мин" in text
    assert "НЕ котировки реального времени" in text


def test_signal_text_for_otcharts_unchanged():
    cfg = Config(api_key="x")
    text = render_signal(_signal("poll"), cfg)
    assert "REST-опрос" in text
    assert "OTCFeed" not in text


def test_start_and_status_card_mention_provider():
    cfg = _cfg_otcfeed()
    start = render_start(UserState(), cfg)
    assert "OTCFeed" in start
    assert "15 мин" in start

    card = render_status_card(UserState(), cfg)
    assert "OTCFeed" in card
    assert "15 мин" in card


# -- коллектор с провайдером OTCFeed ---------------------------------------
class _FakeProvider:
    name = PROVIDER_OTCFEED

    def __init__(self) -> None:
        self.calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def start(self):
        return None

    async def close(self):
        return None

    async def fetch_usage(self):
        return {"plan": "free", "requests": {"used": 0, "quota": 2000}}

    async def candles(self, symbol, tf=60, limit=500, before=None, to=None):
        self.calls += 1
        now = int(time.time())
        base = now - (now % 60) - 300
        bars = []
        for i in range(6):
            bars.append(
                {
                    "time": base + i * 60,
                    "open": 1.1,
                    "high": 1.2,
                    "low": 1.0,
                    "close": 1.15,
                    "complete": True,
                }
            )
        return {"provider": PROVIDER_OTCFEED, "symbol": symbol, "tf": tf, "candles": bars}


@pytest.mark.asyncio
async def test_collector_poll_mode_with_otcfeed(tmp_path, monkeypatch):
    from otcbot import collector as collector_mod

    fake = _FakeProvider()
    monkeypatch.setattr(collector_mod, "build_provider", lambda cfg: fake)

    cfg = Config(
        api_key="x",
        provider=PROVIDER_OTCFEED,
        broker="pocketoption",
        otcfeed_api_key="otcf_test",
        db_path=str(tmp_path / "db.sqlite3"),
        symbols=["EURUSD_otc"],
        mode="poll",
        timeframes=[60, 120],
        poll_timeframes=[60],
        poll_limit=100,
        stale_after_sec=60,
    )
    cfg.otcfeed_poll_interval_sec = 1
    collector = Collector(cfg)
    task = asyncio.create_task(collector.run())
    await asyncio.sleep(2.0)
    collector.stop()
    await asyncio.wait_for(task, timeout=15)

    from otcbot.storage import Storage

    async with Storage(cfg.db_path) as st:
        counts = await st.counts()
        assert counts["candles"] > 0
        candle = await st.last_candle("EURUSD_otc", 60)
        assert candle is not None
        assert candle["source"] == "otcfeed_poll"
        tick = await st.last_tick()
        assert tick is not None
        assert tick["source"] == "otcfeed_poll"
        # M2 собирается локально из минутных баров
        own = await st.last_candle("EURUSD_otc", 120)
        assert own is not None
        assert own["source"] == "own_otcfeed_poll"
