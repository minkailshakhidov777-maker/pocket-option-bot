"""Тесты мультиаккаунта OTCFeed, ручной разметки 🟢/🔴 и /status."""

from __future__ import annotations

import json

import pytest

from otcbot.accounts import AccountPool, parse_keys, utc_day
from otcbot.config import PROVIDER_OTCFEED, load_config
from otcbot.otcfeed import OtcfeedDailyLimitError, OtcfeedError
from otcbot.providers import OtcfeedProvider
from otcbot.storage import Storage
from otcbot.tg_ui import (
    history_mark_keyboard,
    parse_callback,
    render_manual_stats,
    render_stats_with_manual,
    signal_mark_keyboard,
)


# -- пул аккаунтов --------------------------------------------------------
def test_parse_keys_csv_and_json():
    assert parse_keys("a,b , c") == ["a", "b", "c"]
    assert parse_keys('["x","y"]') == ["x", "y"]
    assert parse_keys(None) == []
    assert parse_keys("[broken") == ["[broken"]


def test_pool_limit_five_charts_per_account():
    pool = AccountPool(["k1", "k2"], charts_limit=5)
    for i in range(6):
        idx = pool.pick_account(f"SYM{i}")
        assert idx is not None
        pool.open_chart(idx, f"SYM{i}")
    # На аккаунт - не больше 5 разных пар.
    assert all(len(acc.charts) <= 5 for acc in pool.accounts)


def test_pool_round_robin_over_accounts():
    pool = AccountPool(["k1", "k2", "k3"], charts_limit=5)
    owners = []
    for i in range(3):
        idx = pool.pick_account(f"S{i}")
        pool.open_chart(idx, f"S{i}")
        owners.append(idx)
    assert sorted(owners) == [0, 1, 2]


def test_pool_keeps_symbol_with_same_account():
    pool = AccountPool(["k1", "k2"], charts_limit=5)
    idx = pool.pick_account("EURUSD_otc")
    pool.open_chart(idx, "EURUSD_otc")
    assert pool.pick_account("EURUSD_otc") == idx


def test_pool_resets_counters_on_new_utc_day():
    pool = AccountPool(["k1"], charts_limit=5)
    pool.open_chart(0, "EURUSD_otc")
    pool.note_request(0)
    assert pool.accounts[0].charts and pool.accounts[0].requests == 1
    assert pool.ensure_day(now=0.0) is True
    assert pool.accounts[0].charts == []
    assert pool.accounts[0].requests == 0


def test_pool_marks_exhausted_account():
    pool = AccountPool(["k1", "k2"], charts_limit=5)
    pool.mark_exhausted(0)
    assert pool.accounts[0].exhausted
    assert pool.pick_account("EURUSD_otc") == 1


def test_pool_state_roundtrip():
    pool = AccountPool(["k1", "k2"], charts_limit=5, requests_limit=2000)
    pool.open_chart(0, "EURUSD_otc")
    pool.note_request(0)
    state = pool.save()
    assert state["day"] == utc_day()
    other = AccountPool(["k1", "k2"], charts_limit=5, requests_limit=2000)
    assert other.load(json.dumps(state)) is True
    assert other.accounts[0].charts == ["EURUSD_otc"]
    assert other.accounts[0].requests == 1


def test_pool_status_reports_limits():
    pool = AccountPool(["k1"], charts_limit=5, requests_limit=2000)
    pool.open_chart(0, "EURUSD_otc")
    status = pool.status()[0]
    assert status["charts_used"] == 1
    assert status["charts_limit"] == 5
    assert status["charts_remaining"] == 4
    assert status["requests_limit"] == 2000
    assert status["requests_remaining"] == 2000


# -- конфигурация ---------------------------------------------------------
def test_config_multi_account(monkeypatch):
    monkeypatch.setenv("PROVIDER", "otcfeed")
    monkeypatch.setenv("OTCFEED_API_KEYS", "k1,k2,k3")
    monkeypatch.setenv("OTCFEED_ACCOUNTS", "3")
    monkeypatch.delenv("OTCFEED_API_KEY", raising=False)
    monkeypatch.delenv("SYMBOLS", raising=False)
    monkeypatch.delenv("SYMBOL", raising=False)
    cfg = load_config()
    assert cfg.otcfeed_keys == ["k1", "k2", "k3"]
    assert cfg.max_symbols == 15
    assert len(cfg.symbols) == 15


def test_config_legacy_key_is_first_account(monkeypatch):
    monkeypatch.setenv("PROVIDER", "otcfeed")
    monkeypatch.setenv("OTCFEED_API_KEY", "legacy")
    monkeypatch.setenv("OTCFEED_API_KEYS", "k2")
    cfg = load_config()
    assert cfg.otcfeed_keys[0] == "legacy"


def test_config_accounts_capped_at_three(monkeypatch):
    monkeypatch.setenv("PROVIDER", "otcfeed")
    monkeypatch.setenv("OTCFEED_API_KEYS", "k1,k2,k3,k4")
    monkeypatch.setenv("OTCFEED_ACCOUNTS", "9")
    cfg = load_config()
    assert len(cfg.otcfeed_keys) == 3


def test_config_symbols_env_overrides(monkeypatch):
    monkeypatch.setenv("PROVIDER", "otcfeed")
    monkeypatch.setenv("OTCFEED_API_KEY", "k1")
    monkeypatch.setenv("SYMBOLS", "EURUSD_otc,GBPUSD_otc")
    cfg = load_config()
    assert cfg.symbols == ["EURUSD_otc", "GBPUSD_otc"]


# -- провайдер: переключение при 403 ---------------------------------------
class _FakeClient:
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
    cfg = load_config({"PROVIDER": "otcfeed", "OTCFEED_API_KEYS": "k1,k2,k3"})
    provider = OtcfeedProvider(cfg)
    clients = {}
    for idx, fail in fails.items():
        client = _FakeClient(fail=fail)
        clients[idx] = client
    provider._clients = [clients[i] for i in sorted(clients)]
    return provider


@pytest.mark.asyncio
async def test_provider_switches_account_on_daily_limit():
    provider = _provider_with_clients({0: True, 1: False, 2: False})
    payload = await provider.candles("EURUSD_otc", tf=60)
    assert payload["local_symbol"] == "EURUSD_otc"
    # Первый аккаунт исчерпан - запрос ушёл ко второму.
    assert provider._clients[0].calls == ["po.EURUSD_otc"]
    assert provider._clients[1].calls == ["po.EURUSD_otc"]
    assert provider.pool.accounts[0].exhausted is True
    assert provider.pool.accounts[0].charts == []
    assert provider.pool.accounts[1].charts == ["EURUSD_otc"]


@pytest.mark.asyncio
async def test_provider_all_accounts_exhausted_raises():
    provider = _provider_with_clients({0: True, 1: True, 2: True})
    with pytest.raises(OtcfeedDailyLimitError):
        await provider.candles("EURUSD_otc", tf=60)


@pytest.mark.asyncio
async def test_provider_counts_request_and_chart_per_account():
    provider = _provider_with_clients({0: False, 1: False, 2: False})
    await provider.candles("EURUSD_otc", tf=60)
    assert provider.pool.accounts[0].requests == 1
    assert provider.pool.accounts[0].charts == ["EURUSD_otc"]


def test_provider_pool_state_exposed():
    provider = _provider_with_clients({0: False, 1: False, 2: False})
    state = provider.pool_state()
    assert "accounts" in state and "charts_limit" in state


# -- ручная разметка ------------------------------------------------------
def _mk_signal(storage, pair="EURUSD_otc", tf=300, direction="BUY"):
    import time as _time

    class _Sig:
        def __init__(self) -> None:
            self.pair = pair
            self.direction = direction
            self.timeframe = tf
            self.entry_ts = int(_time.time())
            self.expiry_ts = self.entry_ts + tf
            self.score = 80.0
            self.reasons = []
            self.confirmations = []
            self.components = {}
            self.data_age_sec = 100
            self.data_source = "otcfeed_poll"
            self.latency_ms = 10
            self.quote_age_ms = 50
            self.payout = 92.0
            self.entry_price = 1.1

        def as_dict(self):
            return {
                "pair": self.pair,
                "direction": self.direction,
                "timeframe": self.timeframe,
                "entry_ts": self.entry_ts,
                "expiry_ts": self.expiry_ts,
                "score": self.score,
                "reasons": self.reasons,
                "confirmations": self.confirmations,
                "components": self.components,
                "data_age_sec": self.data_age_sec,
                "data_source": self.data_source,
                "latency_ms": self.latency_ms,
                "quote_age_ms": self.quote_age_ms,
                "payout": self.payout,
                "entry_price": self.entry_price,
            }

    return _Sig()


@pytest.mark.asyncio
async def test_mark_signal_result_is_idempotent(tmp_path):
    storage = Storage(tmp_path / "t.sqlite3")
    await storage.connect()
    try:
        sid = await storage.save_signal(_mk_signal(storage))
        first = await storage.mark_signal_result(sid, "UP")
        assert first["changed"] is True
        second = await storage.mark_signal_result(sid, "DOWN")
        assert second["changed"] is False
        assert second["result"] == "UP"
        row = await storage.signal_by_id(sid)
        assert row["user_result"] == "UP"
        assert row["user_result_ts"]
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_mark_signal_result_rejects_unknown_value(tmp_path):
    storage = Storage(tmp_path / "t.sqlite3")
    await storage.connect()
    try:
        sid = await storage.save_signal(_mk_signal(storage))
        with pytest.raises(ValueError):
            await storage.mark_signal_result(sid, "SIDEWAYS")
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_manual_stats_counts_winrate_and_pnl(tmp_path):
    storage = Storage(tmp_path / "t.sqlite3")
    await storage.connect()
    try:
        sid1 = await storage.save_signal(_mk_signal(storage))
        sid2 = await storage.save_signal(_mk_signal(storage))
        sid3 = await storage.save_signal(_mk_signal(storage))
        await storage.mark_signal_result(sid1, "UP")
        await storage.mark_signal_result(sid2, "DOWN")
        stats = await storage.manual_stats(days=30)
        assert stats["signals"] == 3
        assert stats["marked"] == 2
        assert stats["unmarked"] == 1
        assert stats["wins"] == 1
        assert stats["losses"] == 1
        assert stats["winrate"] == 0.5
        assert stats["pnl_units"] == pytest.approx(0.92 - 1.0)
        assert "EURUSD_otc" in stats["by_pair"]
    finally:
        await storage.close()


# -- UI: кнопки -----------------------------------------------------------
def test_signal_mark_keyboard_buttons():
    kb = signal_mark_keyboard(42)
    data = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert "ui:mark:42:UP" in data
    assert "ui:mark:42:DOWN" in data


def test_history_mark_keyboard_limited_to_five():
    rows = [{"id": i, "user_result": None} for i in range(1, 9)]
    kb = history_mark_keyboard(rows)
    marks = [
        b.callback_data
        for row in kb.inline_keyboard
        for b in row
        if b.callback_data.startswith("ui:mark:")
    ]
    signals = {m.split(":")[2] for m in marks}
    assert signals == {"1", "2", "3", "4", "5"}


def test_parse_callback_for_mark():
    parsed = parse_callback("ui:mark:7:UP")
    assert parsed is not None
    assert parsed.action == "mark"
    assert parsed.arg == "7:UP"


def test_render_manual_stats_text():
    lines = render_manual_stats(
        {
            "signals": 10,
            "marked": 4,
            "unmarked": 6,
            "wins": 3,
            "losses": 1,
            "winrate": 0.75,
            "pnl_units": 0.4,
            "by_pair": {"EURUSD_otc": {"signals": 4, "winrate": 0.75}},
            "by_timeframe": {},
            "by_direction": {},
        }
    )
    text = "\n".join(lines)
    assert "размечено вручную: 4" in text
    assert "75" in text


def test_render_stats_with_manual_appends_block():
    text = render_stats_with_manual({}, 30, {"signals": 0})
    assert isinstance(text, str)


# -- /status --------------------------------------------------------------
def test_render_status_shows_accounts_and_pairs():
    from otcbot.quality import HealthSnapshot
    from otcbot.telegram_app import render_status

    snap = HealthSnapshot(
        mode="poll",
        venue="otc",
        symbols=["EURUSD_otc", "GBPUSD_otc"],
        provider="otcfeed",
        broker="pocketoption",
        data_delay_min=15,
        accounts_count=3,
        accounts=[
            {
                "index": 0,
                "charts_used": 2,
                "charts_limit": 5,
                "charts_remaining": 3,
                "requests_used": 10,
                "requests_limit": 2000,
                "requests_remaining": 1990,
                "exhausted": False,
            },
            {
                "index": 1,
                "charts_used": 5,
                "charts_limit": 5,
                "charts_remaining": 0,
                "requests_used": 100,
                "requests_limit": 2000,
                "requests_remaining": 1900,
                "exhausted": True,
            },
        ],
    )
    text = render_status(None, snap)
    assert "provider: otcfeed" in text
    assert "accounts: 3" in text
    assert "tracked pairs: 2" in text
    assert "charts 2/5 (left 3)" in text
    assert "daily limit reached" in text


def test_snapshot_accounts_from_meta(tmp_path, monkeypatch):
    """Состояние пула читается из SQLite-мета и попадает в снимок."""
    import asyncio

    from otcbot.quality import build_snapshot

    monkeypatch.setenv("PROVIDER", "otcfeed")
    monkeypatch.setenv("OTCFEED_API_KEY", "k1")
    monkeypatch.delenv("OTCFEED_API_KEYS", raising=False)
    monkeypatch.delenv("OTCFEED_ACCOUNTS", raising=False)

    async def _run():
        storage = Storage(tmp_path / "s.sqlite3")
        await storage.connect()
        await storage.set_meta(
            "otcfeed_accounts_state",
            json.dumps(
                {
                    "day": utc_day(),
                    "charts_limit": 5,
                    "requests_limit": 2000,
                    "accounts": [
                        {
                            "index": 0,
                            "charts": ["EURUSD_otc"],
                            "opened": {"EURUSD_otc": 1.0},
                            "requests": 7,
                            "exhausted": False,
                        }
                    ],
                }
            ),
        )
        cfg = load_config()
        snap = await build_snapshot(storage, cfg)
        await storage.close()
        return snap

    snap = asyncio.run(_run())
    assert snap.accounts_count == 1
    assert snap.accounts[0]["charts_used"] == 1
    assert snap.accounts[0]["requests_used"] == 7
    assert snap.accounts[0]["charts_remaining"] == 4
