"""Тесты перехода Free -> Lite: выбор режима и прогрев истории.

Сценарий: пользователь покупает тариф Lite, и бот должен сам перейти на
живой поток SSE, прогреть базу историей (иначе индикаторам не на чем
считаться) и корректно откатиться на опрос, если поток провайдер не даёт.
"""

from __future__ import annotations

import asyncio

import pytest

from otcbot.collector import Collector
from otcbot.config import Config
from otcbot.live import PLAN_FREE, PLAN_LITE, choose_mode, detect_plan
from otcbot.mock_server import MockOTChartsServer
from otcbot.storage import Storage


# -- определение тарифа ---------------------------------------------------
def test_detect_plan_variants():
    assert detect_plan({"plan": "lite"}) == PLAN_LITE
    assert detect_plan({"plan_name": "API Lite"}) == PLAN_LITE
    assert detect_plan({"data": {"plan": "free"}}) == PLAN_FREE
    assert detect_plan({"usage": {"limit": 7000}}) == PLAN_LITE
    assert detect_plan({"daily_limit": 7000}) == PLAN_LITE
    assert detect_plan({"streams": 1}) == PLAN_LITE
    assert detect_plan({"limit": 200}) == PLAN_FREE
    assert detect_plan(None) is None


def test_choose_mode_by_plan():
    assert choose_mode("auto", {"plan": "lite"}) == "sse"
    assert choose_mode("auto", {"plan": "free"}) == "poll"
    assert choose_mode("free", {"plan": "lite"}) == "poll"
    assert choose_mode("lite", {"plan": "free"}) == "poll"
    assert choose_mode("lite", {"plan": "lite"}) == "sse"
    # usage недоступен - безопасный опрос
    assert choose_mode("auto", None) == "poll"


# -- авто-переключение при появлении тарифа ------------------------------
@pytest.mark.asyncio
async def test_resolve_mode_switches_to_sse_when_plan_is_lite(tmp_path, monkeypatch):
    """Симулируем покупку Lite: /v1/usage отдаёт plan=lite -> выбирается SSE."""
    cfg = Config(
        api_key="mock-key",
        db_path=str(tmp_path / "db.sqlite3"),
        symbols=["EURUSD_otc"],
        mode="poll",       # в окружении остаётся poll
        live_mode="auto",
        timeframes=[60, 120],
    )
    collector = Collector(cfg)
    async with Storage(cfg.db_path) as st:
        collector.storage = st

        async def fake_usage(self):
            return {"plan": "lite", "limit": 7000, "streams": 1}

        monkeypatch.setattr(
            "otcbot.collector.OtChartsClient.fetch_usage", fake_usage, raising=True
        )
        mode = await collector._resolve_mode()
        assert mode == "sse"


@pytest.mark.asyncio
async def test_resolve_mode_stays_poll_on_free_plan(tmp_path, monkeypatch):
    cfg = Config(
        api_key="mock-key",
        db_path=str(tmp_path / "db.sqlite3"),
        symbols=["EURUSD_otc"],
        mode="poll",
        live_mode="auto",
        timeframes=[60, 120],
    )
    collector = Collector(cfg)
    async with Storage(cfg.db_path) as st:
        collector.storage = st

        async def fake_usage(self):
            return {"plan": "free", "limit": 200}

        monkeypatch.setattr(
            "otcbot.collector.OtChartsClient.fetch_usage", fake_usage, raising=True
        )
        mode = await collector._resolve_mode()
        assert mode == "poll"


# -- прогрев истории перед живым потоком ----------------------------------
@pytest.mark.asyncio
async def test_warmup_history_loads_candles_before_stream(tmp_path):
    """В SSE-режиме база должна быть прогрета, иначе индикаторы считать нечем."""
    with MockOTChartsServer() as server:
        cfg = Config(
            api_key="mock-key",
            base_url=server.base_url,
            db_path=str(tmp_path / "db.sqlite3"),
            symbols=["EURUSD_otc"],
            mode="sse",
            timeframes=[60, 120],
        )
        collector = Collector(cfg)
        async with Storage(cfg.db_path) as st:
            collector.storage = st
            await collector._warmup_history()

        async with Storage(cfg.db_path) as st:
            counts = await st.counts()
            assert counts["candles"] > 0
            own = await st.last_candle("EURUSD_otc", 120)
            assert own is not None
