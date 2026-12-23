"""Тесты дневного бюджета OTCFeed Free: лимит 50/сутки на ключ, 429, сброс 00:00 UTC, failover."""

from __future__ import annotations

import datetime as dt
import json

import httpx
import pytest

from otcbot.accounts import MODE_KEY, MODE_PREVIEW, AccountPool, STATE_KEY, utc_day
from otcbot.collector import LAST_POLLED_KEY, Collector
from otcbot.config import Config, load_config
from otcbot.otcfeed import (
    OtcfeedClient,
    OtcfeedDailyLimitError,
    OtcfeedDailyRequestLimitError,
    OtcfeedRateLimitError,
)
from otcbot.providers import OtcfeedProvider
from otcbot.quota import DailyQuota
from otcbot.storage import Storage


def _resp(status, body="", headers=None):
    return httpx.Response(
        status,
        text=body,
        headers=headers or {},
        request=httpx.Request("GET", "https://otcfeed.com/v1/candles"),
    )


# -- 1. фактический лимит и конфиг ----------------------------------------
def test_daily_request_limit_default_is_50_and_effective_45():
    cfg = Config()
    assert cfg.otcfeed_daily_request_limit == 50
    assert cfg.otcfeed_daily_limit == 50
    assert cfg.otcfeed_effective_request_limit == 45


def test_env_daily_request_limit_and_legacy_fallback(monkeypatch):
    monkeypatch.setenv("PROVIDER", "otcfeed")
    monkeypatch.setenv("OTCFEED_API_KEYS", "k1,k2,k3")
    monkeypatch.setenv("SYMBOLS", "S1,S2,S3,S4,S5")
    for name in ("OTCFEED_DAILY_REQUEST_LIMIT", "OTCFEED_DAILY_LIMIT"):
        monkeypatch.delenv(name, raising=False)
    cfg = load_config()
    assert cfg.otcfeed_daily_request_limit == 50
    assert cfg.otcfeed_budget()["planned_requests_per_day"] <= 150

    monkeypatch.setenv("OTCFEED_DAILY_LIMIT", "40")
    assert load_config().otcfeed_daily_request_limit == 40

    # Новое имя важнее старого.
    monkeypatch.setenv("OTCFEED_DAILY_REQUEST_LIMIT", "50")
    assert load_config().otcfeed_daily_request_limit == 50


def test_budget_fits_three_keys_and_keeps_priority_pairs(monkeypatch):
    monkeypatch.setenv("PROVIDER", "otcfeed")
    monkeypatch.setenv("OTCFEED_API_KEYS", "k1,k2,k3")
    monkeypatch.setenv("SYMBOLS", ",".join(f"S{i}" for i in range(10)))
    for name in (
        "OTCFEED_PRIORITY_SYMBOLS",
        "OTCFEED_PRIORITY_INTERVAL_SEC",
        "OTCFEED_NORMAL_INTERVAL_SEC",
        "OTCFEED_DAILY_REQUEST_LIMIT",
        "OTCFEED_DAILY_LIMIT",
        "OTCFEED_REQUEST_RESERVE_RATIO",
    ):
        monkeypatch.delenv(name, raising=False)
    cfg = load_config()
    budget = cfg.otcfeed_budget()
    assert cfg.poll_priority_symbols() == ["S0", "S1", "S2"]
    assert budget["priority_interval_sec"] == 3600
    assert budget["normal_interval_sec"] == 21600
    assert budget["planned_requests_per_day"] <= budget["effective_limit_total"] <= 150
    assert budget["headroom"] > 0


# -- 2. 429: суточный vs минутный -----------------------------------------
def test_429_daily_message_is_daily_request_limit():
    body = (
        "Free plan daily limit reached (50 requests a day, resets at 00:00 UTC)"
    )
    with pytest.raises(OtcfeedDailyRequestLimitError) as exc:
        OtcfeedClient._decode(_resp(429, body))
    assert isinstance(exc.value, OtcfeedRateLimitError)
    assert getattr(exc.value, "daily", False) is True


def test_429_minute_throttle_is_not_daily():
    with pytest.raises(OtcfeedRateLimitError) as exc:
        OtcfeedClient._decode(_resp(429, "slow down", {"Retry-After": "5"}))
    assert not isinstance(exc.value, OtcfeedDailyRequestLimitError)
    assert exc.value.retry_after == 5.0


def test_429_long_retry_after_is_daily():
    with pytest.raises(OtcfeedDailyRequestLimitError):
        OtcfeedClient._decode(_resp(429, "limit", {"Retry-After": "7200"}))


# -- 3. учёт расхода на ключ и запас --------------------------------------
def test_pool_stops_key_at_effective_limit_before_429():
    pool = AccountPool(["k1", "k2"], charts_limit=5, requests_limit=50, reserve_ratio=0.1)
    assert pool.effective_requests_limit == 45
    for _ in range(45):
        pool.note_request(0)
    assert pool.accounts[0].requests == 45
    assert pool.has_capacity(0) is False
    assert pool.has_capacity(1) is True
    assert pool.pick_account("S1") == 1
    status = pool.status()[0]
    assert status["requests_used"] == 45
    assert status["requests_limit"] == 50
    assert status["requests_effective_limit"] == 45
    assert status["requests_remaining"] == 0


def test_pool_balances_symbols_across_three_keys():
    pool = AccountPool(["k1", "k2", "k3"], charts_limit=5, requests_limit=50, reserve_ratio=0.1)
    for i in range(10):
        idx = pool.pick_account(f"S{i}")
        pool.open_chart(idx, f"S{i}")
        pool.note_request(idx)
    loads = sorted(len(acc.charts) for acc in pool.accounts)
    assert loads == [3, 3, 4]


def test_pool_skips_exhausted_owner_and_moves_symbol():
    pool = AccountPool(["k1", "k2"], charts_limit=5, requests_limit=50, reserve_ratio=0.1)
    idx = pool.pick_account("S1")
    pool.open_chart(idx, "S1")
    pool.mark_exhausted(idx)
    assert pool.pick_account("S1") != idx
    other = pool.pick_account("S1")
    pool.open_chart(other, "S1")
    assert pool.owner_of("S1") == other
    assert pool.accounts[idx].charts == []


# -- 4. сброс в 00:00 UTC --------------------------------------------------
def _ts(y, m, d, hh=0, mm=0):
    return dt.datetime(y, m, d, hh, mm, tzinfo=dt.timezone.utc).timestamp()


def test_pool_resets_requests_and_exhaustion_at_utc_midnight():
    pool = AccountPool(["k1", "k2"], charts_limit=5, requests_limit=50, reserve_ratio=0.1)
    before = _ts(2026, 12, 23, 23, 59)
    after = _ts(2026, 12, 24, 0, 1)
    pool.ensure_day(before)
    pool.note_request(0)
    pool.note_request(0)
    pool.mark_exhausted(0)
    pool.set_mode("S1", MODE_PREVIEW)
    assert pool.ensure_day(before) is False
    assert pool.ensure_day(after) is True
    assert pool.accounts[0].requests == 0
    assert pool.accounts[0].exhausted is False
    assert pool.has_capacity(0) is True
    assert pool.mode_of("S1") == MODE_KEY


def test_daily_quota_resets_at_utc_midnight_not_local():
    q = DailyQuota(None, daily_limit=135)
    before = _ts(2026, 12, 23, 23, 59)
    after = _ts(2026, 12, 24, 0, 1)
    q.note_request(50, now=before)
    assert q.used == 50
    q.rollover(now=before)
    assert q.used == 50
    q.rollover(now=after)
    assert q.used == 0
    assert q.day == "2026-12-24"


# -- 5. провайдер: 429 daily -> следующий ключ -> preview ------------------
class _FakeClient:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[str] = []

    async def fetch_candles(self, symbol, tf="1m", limit=100, to_ts=None):
        self.calls.append(symbol)
        if self.error is not None:
            raise self.error
        return {"candles": [], "symbol": symbol}

    async def start(self):
        return None

    async def close(self):
        return None


def _provider(clients: list[_FakeClient], symbols=("S1",)) -> OtcfeedProvider:
    cfg = load_config(
        {
            "PROVIDER": "otcfeed",
            "OTCFEED_API_KEYS": ",".join(f"k{i + 1}" for i in range(len(clients))),
            "SYMBOLS": ",".join(symbols),
        }
    )
    cfg.otcfeed_daily_request_limit = 50
    cfg.otcfeed_request_reserve_ratio = 0.1
    provider = OtcfeedProvider(cfg)
    provider._clients = list(clients)
    return provider


@pytest.mark.asyncio
async def test_provider_429_daily_fails_over_to_next_key():
    daily = OtcfeedDailyRequestLimitError("Free plan daily limit reached", 3600)
    provider = _provider([_FakeClient(daily), _FakeClient()])
    payload = await provider.candles("S1", tf=60)
    assert payload["local_symbol"] == "S1"
    assert provider._clients[0].calls == ["po.S1"]
    assert provider._clients[1].calls == ["po.S1"]
    assert provider.pool.accounts[0].exhausted is True
    assert provider.pool.accounts[0].requests == 1
    assert provider.pool.accounts[1].requests == 1
    assert provider.mode_of("S1") == MODE_KEY

    # Следующий запрос уже не идёт на исчерпанный ключ.
    await provider.candles("S1", tf=60)
    assert provider._clients[0].calls == ["po.S1"]
    assert provider._clients[1].calls == ["po.S1", "po.S1"]


@pytest.mark.asyncio
async def test_provider_all_keys_429_daily_switches_everything_to_preview():
    daily = OtcfeedDailyRequestLimitError("Free plan daily limit reached", 3600)
    provider = _provider(
        [_FakeClient(daily), _FakeClient(daily)],
        symbols=("S1", "S2"),
    )
    with pytest.raises(OtcfeedDailyLimitError):
        await provider.candles("S1", tf=60)
    assert provider.all_accounts_exhausted() is True
    switched = provider.switch_all_to_preview()
    assert "S2" in switched
    assert provider.modes_map() == {"S1": MODE_PREVIEW, "S2": MODE_PREVIEW}


@pytest.mark.asyncio
async def test_provider_minute_429_does_not_exhaust_key():
    provider = _provider([_FakeClient(OtcfeedRateLimitError("429 slow", 5.0)), _FakeClient()])
    with pytest.raises(OtcfeedRateLimitError) as exc:
        await provider.candles("S1", tf=60)
    assert not isinstance(exc.value, OtcfeedDailyRequestLimitError)
    assert provider.pool.accounts[0].exhausted is False
    assert provider.pool.accounts[0].requests == 1
    assert provider.pool.accounts[1].requests == 0
    assert provider.mode_of("S1") == MODE_KEY


@pytest.mark.asyncio
async def test_provider_avoids_key_with_no_request_budget_left():
    provider = _provider([_FakeClient(), _FakeClient()])
    provider.pool.accounts[0].requests = 45  # рабочий потолок 45 из 50
    await provider.candles("S1", tf=60)
    assert provider._clients[0].calls == []
    assert provider._clients[1].calls == ["po.S1"]


# -- 6. персистентность расхода в SQLite ----------------------------------
@pytest.mark.asyncio
async def test_requests_usage_persisted_in_sqlite(tmp_path):
    storage = Storage(tmp_path / "db.sqlite3")
    await storage.connect()
    pool = AccountPool(["k1", "k2"], charts_limit=5, requests_limit=50, reserve_ratio=0.1)
    pool.note_request(0)
    pool.note_request(0)
    pool.mark_exhausted(1)
    await storage.set_meta(STATE_KEY, json.dumps(pool.save()))

    restored = AccountPool(["k1", "k2"], charts_limit=5, requests_limit=50, reserve_ratio=0.1)
    assert restored.load(await storage.get_meta(STATE_KEY)) is True
    assert restored.accounts[0].requests == 2
    assert restored.accounts[1].exhausted is True
    assert restored.status()[0]["requests_remaining"] == 43
    await storage.close()


# -- 7. планировщик ротации и суточный бюджет ------------------------------
class _ModeKeyProvider:
    def mode_of(self, symbol: str) -> str:
        return MODE_KEY


def _scheduler_cfg(monkeypatch) -> Config:
    monkeypatch.setenv("PROVIDER", "otcfeed")
    monkeypatch.setenv("OTCFEED_API_KEYS", "k1,k2,k3")
    monkeypatch.setenv("SYMBOLS", ",".join(f"S{i}" for i in range(10)))
    for name in (
        "OTCFEED_PRIORITY_SYMBOLS",
        "OTCFEED_PRIORITY_INTERVAL_SEC",
        "OTCFEED_NORMAL_INTERVAL_SEC",
        "OTCFEED_DAILY_REQUEST_LIMIT",
        "OTCFEED_DAILY_LIMIT",
        "OTCFEED_REQUEST_RESERVE_RATIO",
    ):
        monkeypatch.delenv(name, raising=False)
    return load_config()


def test_scheduler_polls_priority_hourly_and_others_every_six_hours(tmp_path, monkeypatch):
    cfg = _scheduler_cfg(monkeypatch)
    collector = Collector(cfg, storage=None)  # type: ignore[arg-type]
    provider = _ModeKeyProvider()
    start = _ts(2026, 12, 24, 0, 0)
    last_polled = {s: start for s in cfg.symbols}

    preview, due = collector._select_due_symbols(provider, last_polled, start + 300)
    assert preview == []
    assert due == []

    preview, due = collector._select_due_symbols(provider, last_polled, start + 3600)
    assert due == ["S0", "S1", "S2"]

    preview, due = collector._select_due_symbols(provider, last_polled, start + 21600)
    assert due[:3] == ["S0", "S1", "S2"]
    assert sorted(due) == sorted(cfg.symbols)


def test_simulated_day_stays_within_150_requests(tmp_path, monkeypatch):
    cfg = _scheduler_cfg(monkeypatch)
    collector = Collector(cfg, storage=None)  # type: ignore[arg-type]
    provider = _ModeKeyProvider()
    now = _ts(2026, 12, 24, 0, 0)
    last_polled: dict[str, float] = {}
    total = 0
    for _ in range(86400 // 300):
        _, due = collector._select_due_symbols(provider, last_polled, now)
        for symbol in due:
            total += 1  # один запрос M1 на пару, M2/M5 считаются локально
            last_polled[symbol] = now
        now += 300
    assert total <= 150
    assert total <= cfg.otcfeed_budget()["effective_limit_total"]
    # В сутках ровно 24 опроса приоритетных пар и 4 опроса остальных.
    assert total == 3 * 24 + 7 * 4
    # Оценка бюджета сознательно с запасом (учитывает стартовый прогрев).
    assert total <= cfg.otcfeed_budget()["planned_requests_per_day"]


@pytest.mark.asyncio
async def test_last_polled_roundtrip_through_storage(tmp_path):
    storage = Storage(tmp_path / "db.sqlite3")
    await storage.connect()
    collector = Collector(Config(symbols=["S1"]), storage=storage)
    await collector._save_last_polled({"S1": 12345.0})
    assert await collector._restore_last_polled() == {"S1": 12345.0}
    assert LAST_POLLED_KEY == "otcfeed_last_polled"
    await storage.close()
