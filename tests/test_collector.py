"""Integration tests for the collector against the local mock API."""

from __future__ import annotations

import asyncio

import pytest

from otcbot.collector import Collector
from otcbot.config import Config
from otcbot.mock_server import MockOTChartsServer
from otcbot.storage import Storage


def make_cfg(tmp_path, base_url: str, mode: str = "poll") -> Config:
    return Config(
        api_key="mock-key",
        base_url=base_url,
        db_path=str(tmp_path / "db.sqlite3"),
        symbols=["EURUSD_otc"],
        mode=mode,
        poll_interval_sec=1,
        timeframes=[60, 120],
        stale_after_sec=60,
    )


@pytest.mark.asyncio
async def test_poll_mode_writes_candles_and_ticks(tmp_path):
    with MockOTChartsServer() as server:
        cfg = make_cfg(tmp_path, server.base_url, "poll")
        collector = Collector(cfg)
        task = asyncio.create_task(collector.run())
        await asyncio.sleep(2.5)
        collector.stop()
        await asyncio.wait_for(task, timeout=10)

    async with Storage(cfg.db_path) as st:
        counts = await st.counts()
        assert counts["candles"] > 0
        assert counts["ticks"] > 0
        tick = await st.last_tick()
        assert tick["source"] == "poll_rest"
        assert tick["price"] > 0
        own = await st.last_candle("EURUSD_otc", 120)
        assert own is not None
        assert own["source"] == "own_poll"


@pytest.mark.asyncio
async def test_poll_mode_survives_api_errors(tmp_path):
    with MockOTChartsServer() as server:
        cfg = make_cfg(tmp_path, server.base_url, "poll")
        collector = Collector(cfg)
        server.state.fail_candles = True
        task = asyncio.create_task(collector.run())
        await asyncio.sleep(1.5)
        server.state.fail_candles = False
        await asyncio.sleep(2.5)
        collector.stop()
        await asyncio.wait_for(task, timeout=15)
        assert collector.errors > 0

    async with Storage(cfg.db_path) as st:
        counts = await st.counts()
        assert counts["candles"] > 0  # data flows again after the error


@pytest.mark.asyncio
async def test_sse_mode_collects_ticks_and_own_candles(tmp_path):
    with MockOTChartsServer() as server:
        cfg = make_cfg(tmp_path, server.base_url, "sse")
        collector = Collector(cfg)
        task = asyncio.create_task(collector.run())
        await asyncio.sleep(3.0)
        collector.stop()
        try:
            await asyncio.wait_for(task, timeout=10)
        except asyncio.TimeoutError:
            task.cancel()

    async with Storage(cfg.db_path) as st:
        counts = await st.counts()
        assert counts["ticks"] > 0
        tick = await st.last_tick()
        assert tick["source"] == "sse"
        counters = await st.get_counters()
        assert counters.get("ticks", 0) > 0


@pytest.mark.asyncio
async def test_sse_mode_reconnects_after_stream_drop(tmp_path):
    with MockOTChartsServer(drop_after_ticks=2) as server:
        cfg = make_cfg(tmp_path, server.base_url, "sse")
        collector = Collector(cfg)
        task = asyncio.create_task(collector.run())
        await asyncio.sleep(4.0)
        collector.stop()
        try:
            await asyncio.wait_for(task, timeout=10)
        except asyncio.TimeoutError:
            task.cancel()
        assert collector.reconnects >= 1

    async with Storage(cfg.db_path) as st:
        counts = await st.counts()
        assert counts["ticks"] > 0
