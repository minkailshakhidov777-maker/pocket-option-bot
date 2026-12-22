"""Тесты режима preview OTCFeed (публичный демо-уровень без ключа)."""

from __future__ import annotations

import json

import httpx
import pytest

from otcbot.accounts import MODE_KEY, MODE_PREVIEW, AccountPool, utc_day
from otcbot.collector import Collector
from otcbot.config import PROVIDER_OTCFEED, Config, load_config
from otcbot.otcfeed import (
    PREVIEW_BAR_LIMIT,
    OtcfeedClient,
    OtcfeedDailyLimitError,
)
from otcbot.providers import OtcfeedProvider
from otcbot.quality import HealthSnapshot, build_snapshot
from otcbot.storage import Storage
from otcbot.telegram_app import render_status


# -- клиент preview --------------------------------------------------------
def _preview_client_with(handler) -> OtcfeedClient:
    client = OtcfeedClient(None, base_url="https://otcfeed.test")
    client._client = httpx.AsyncClient(
        base_url="https://otcfeed.test",
        transport=httpx.MockTransport(handler),
    )
    return client


@pytest.mark.asyncio
async def test_preview_request_has_no_authorization_header():
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["headers"] = dict(request.headers)
        seen["params"] = dict(request.url.params)
        return httpx.Response(
            200,
            json={
                "ok": True,
                "tier": "preview",
                "delayed_minutes": 15,
                "login_required": True,
                "candles": [],
            },
        )

    client = _preview_client_with(handler)
    payload = await client.fetch_preview_candles("po.EURUSD_otc", tf="1m", limit=5000)
    await client.close()

    # Заголовка Authorization нет - авторизация не обходится.
    assert "authorization" not in {k.lower() for k in seen["headers"]}
    # Провайдер отдаёт максимум 120 баров.
    assert seen["params"]["limit"] == str(PREVIEW_BAR_LIMIT) or int(
        seen["params"]["limit"]
    ) == PREVIEW_BAR_LIMIT
    assert payload["mode"] == MODE_PREVIEW
    assert payload["tier"] == "preview"
    assert payload["delayed_minutes"] == 15
    assert payload["payout"] is None


@pytest.mark.asyncio
async def test_preview_rejects_unsupported_timeframe():
    provider = OtcfeedProvider(
        load_config({"PROVIDER": "otcfeed", "OTCFEED_API_KEY": "k1"})
    )
    with pytest.raises(Exception):
        await provider.preview_candles("EURUSD_otc", tf=900)


# -- переключение key -> preview -------------------------------------------
class _FakeKeyClient:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[str] = []

    async def fetch_candles(self, symbol, tf="1m", limit=100, to_ts=None):
        self.calls.append(symbol)
        if self.fail:
            raise OtcfeedDailyLimitError("daily chart limit reached")
        return {"candles": [], "symbol": symbol}

    async def start(self):
        return None

    async def close(self):
        return None


def _provider_with_clients(fails: dict[int, bool]) -> OtcfeedProvider:
    provider = OtcfeedProvider(
        load_config({"PROVIDER": "otcfeed", "OTCFEED_API_KEYS": "k1,k2,k3"})
    )
    clients = {idx: _FakeKeyClient(fail=fail) for idx, fail in fails.items()}
    provider._clients = [clients[i] for i in sorted(clients)]
    return provider


@pytest.mark.asyncio
async def test_all_accounts_exhausted_switches_symbol_to_preview():
    provider = _provider_with_clients({0: True, 1: True, 2: True})
    with pytest.raises(OtcfeedDailyLimitError):
        await provider.candles("EURUSD_otc", tf=60)
    # Пара переведена на публичный preview-уровень.
    assert provider.mode_of("EURUSD_otc") == MODE_PREVIEW
    assert provider.modes_map() == {"EURUSD_otc": MODE_PREVIEW}
    # Режим сохраняется в состоянии пула (идёт в SQLite).
    assert provider.pool_state()["modes"] == {"EURUSD_otc": MODE_PREVIEW}


@pytest.mark.asyncio
async def test_key_mode_kept_while_account_slot_is_free():
    provider = _provider_with_clients({0: False, 1: False, 2: False})
    payload = await provider.candles("EURUSD_otc", tf=60)
    assert payload["local_symbol"] == "EURUSD_otc"
    assert provider.mode_of("EURUSD_otc") == MODE_KEY
    assert provider.modes_map() == {}
    # Запрос ушёл по ключу, а не в preview.
    assert provider._clients[0].calls == ["po.EURUSD_otc"]


def test_preview_mode_resets_on_new_utc_day():
    pool = AccountPool(["k1"], charts_limit=5)
    pool.set_mode("EURUSD_otc", MODE_PREVIEW)
    assert pool.mode_of("EURUSD_otc") == MODE_PREVIEW
    # Новые сутки - дневной лимит графиков снова доступен.
    pool.ensure_day(now=0.0)
    assert pool.mode_of("EURUSD_otc") == MODE_KEY
    assert pool.modes_map() == {}


def test_pool_state_roundtrip_keeps_modes():
    pool = AccountPool(["k1"], charts_limit=5)
    pool.set_mode("EURUSD_otc", MODE_PREVIEW)
    other = AccountPool(["k1"], charts_limit=5)
    assert other.load(json.dumps(pool.save())) is True
    assert other.mode_of("EURUSD_otc") == MODE_PREVIEW


def test_pool_state_from_previous_day_drops_preview_modes():
    pool = AccountPool(["k1"], charts_limit=5)
    pool.set_mode("EURUSD_otc", MODE_PREVIEW)
    state = pool.save()
    state["day"] = "2000-01-01"
    other = AccountPool(["k1"], charts_limit=5)
    other.load(json.dumps(state))
    assert other.mode_of("EURUSD_otc") == MODE_KEY


# -- сбор в режиме preview -------------------------------------------------
def _bars(start: int, count: int, step: int = 60) -> list[dict]:
    bars = []
    for i in range(count):
        price = 1.1000 + i * 0.0001
        bars.append(
            {
                "time": start + i * step,
                "open": price,
                "high": price + 0.0002,
                "low": price - 0.0002,
                "close": price + 0.0001,
                "volume": 1.0,
                "complete": True,
            }
        )
    return bars


def _preview_cfg(tmp_path) -> Config:
    """Конфигурация OTCFeed для тестов preview (без чтения окружения)."""
    return Config(
        provider=PROVIDER_OTCFEED,
        otcfeed_api_key="k1",
        symbols=["EURUSD_otc"],
        db_path=str(tmp_path / "db.sqlite3"),
        timeframes=[60, 120, 180, 300, 900],
        poll_timeframes=[60],
        mode="poll",
    )


class _FakePreviewProvider:
    """Провайдер, отдающий только публичный preview-уровень."""

    def __init__(self, minute_bars: list[dict], five_bars: list[dict]) -> None:
        self.minute_bars = minute_bars
        self.five_bars = five_bars
        self.calls: list[tuple[str, int]] = []

    def mode_of(self, symbol: str) -> str:
        return MODE_PREVIEW

    async def preview_candles(self, symbol, tf=60, limit=120):
        self.calls.append((symbol, tf))
        bars = self.minute_bars if tf == 60 else self.five_bars
        return {
            "provider": "otcfeed",
            "symbol": symbol,
            "tf": tf,
            "mode": MODE_PREVIEW,
            "candles": bars,
            "delayed_minutes": 15,
            "payout": None,
            "tier": "preview",
            "local_symbol": symbol,
        }


@pytest.mark.asyncio
async def test_collector_saves_preview_bars_and_aggregates_locally(tmp_path):
    start = 360 * 4722222  # кратно 60/120/180/900 - границы UTC
    provider = _FakePreviewProvider(_bars(start, 120), _bars(start, 120, step=300))
    cfg = _preview_cfg(tmp_path)
    storage = Storage(tmp_path / "db.sqlite3")
    await storage.connect()
    collector = Collector(cfg, storage=storage)
    collector.provider = provider  # type: ignore[assignment]

    await collector._poll_preview(provider, "EURUSD_otc")

    # Базовые таймфреймы preview: 1m и 5m.
    assert provider.calls == [("EURUSD_otc", 60), ("EURUSD_otc", 300)]
    minute = await storage.candles("EURUSD_otc", 60, limit=500)
    five = await storage.candles("EURUSD_otc", 300, limit=500)
    assert len(minute) == 120
    assert len(five) == 120
    assert minute[0]["source"] == "otcfeed_preview"
    assert five[0]["source"] == "otcfeed_preview"

    # M2/M3/M15 агрегируются локально из минутных баров.
    m2 = await storage.candles("EURUSD_otc", 120, limit=500)
    m3 = await storage.candles("EURUSD_otc", 180, limit=500)
    m15 = await storage.candles("EURUSD_otc", 900, limit=500)
    assert m2 and m3 and m15
    assert m2[0]["source"] == "own_otcfeed_preview"
    assert m15[0]["source"] == "own_otcfeed_preview"
    assert all(row["time"] % 900 == 0 for row in m15)

    tick = await storage.last_tick()
    assert tick["source"] == "otcfeed_preview"
    await storage.close()


@pytest.mark.asyncio
async def test_collector_preview_history_accumulates_in_db(tmp_path):
    """История копится в SQLite: баров на M15 становится больше."""
    start = 360 * 4722222
    provider = _FakePreviewProvider(_bars(start, 120), _bars(start, 120, step=300))
    cfg = _preview_cfg(tmp_path)
    storage = Storage(tmp_path / "db.sqlite3")
    await storage.connect()
    collector = Collector(cfg, storage=storage)
    collector.provider = provider  # type: ignore[assignment]

    await collector._poll_preview(provider, "EURUSD_otc")
    first = len(await storage.candles("EURUSD_otc", 900, limit=500))
    # Второй опрос приносит новые минутные бары - их больше.
    provider.minute_bars = _bars(start + 120 * 60, 120)
    provider.five_bars = _bars(start + 120 * 300, 120, step=300)
    await collector._poll_preview(provider, "EURUSD_otc")
    second = len(await storage.candles("EURUSD_otc", 900, limit=500))
    assert second > first
    await storage.close()


# -- /status ----------------------------------------------------------------
@pytest.mark.asyncio
async def test_snapshot_reports_source_modes(tmp_path, monkeypatch):
    monkeypatch.setenv("PROVIDER", "otcfeed")
    monkeypatch.setenv("OTCFEED_API_KEY", "k1")
    monkeypatch.setenv("SYMBOLS", "EURUSD_otc,GBPUSD_otc")

    storage = Storage(tmp_path / "s.sqlite3")
    await storage.connect()
    await storage.set_meta(
        "otcfeed_accounts_state",
        json.dumps(
            {
                "day": utc_day(),
                "charts_limit": 5,
                "requests_limit": 2000,
                "accounts": [],
                "modes": {"EURUSD_otc": "preview", "GBPUSD_otc": "key"},
            }
        ),
    )
    cfg = load_config()
    snap = await build_snapshot(storage, cfg)
    await storage.close()

    assert snap.source_modes == {"EURUSD_otc": "preview", "GBPUSD_otc": "key"}
    text = render_status(None, snap)
    assert "EURUSD_otc = preview" in text
    assert "GBPUSD_otc = key" in text
    assert "120" in text
    assert "15" in text


def test_status_card_mentions_preview_mode():
    snap = HealthSnapshot(
        mode="poll",
        venue="otc",
        symbols=["EURUSD_otc"],
        provider="otcfeed",
        broker="pocketoption",
        data_delay_min=15,
        source_modes={"EURUSD_otc": "preview"},
    )
    text = render_status(None, snap)
    assert "preview" in text
    assert "EURUSD_otc" in text
