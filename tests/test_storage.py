"""Storage tests: persistence across restarts, upserts, health and counters."""

from __future__ import annotations

import pytest

from otcbot.storage import Storage


@pytest.mark.asyncio
async def test_ticks_and_candles_survive_reopen(tmp_path):
    path = tmp_path / "db.sqlite3"
    async with Storage(path) as st:
        await st.insert_tick("EURUSD_otc", 1000, 1.1, received_at=123.0, source="sse")
        await st.insert_tick("EURUSD_otc", 1001, 1.2, received_at=124.0, source="sse")
        await st.upsert_candles(
            [
                {
                    "symbol": "EURUSD_otc", "tf": 60, "time": 960,
                    "open": 1.1, "high": 1.3, "low": 1.0, "close": 1.2,
                    "volume": 5, "tick_count": 5, "closed": 1,
                    "source": "own_sse", "received_at": 125.0,
                }
            ]
        )
        await st.set_meta("mode", "sse")
        await st.bump_counter("ticks", 2)

    async with Storage(path) as st:
        assert await st.count("ticks") == 2
        assert await st.count("candles") == 1
        assert await st.get_meta("mode") == "sse"
        counters = await st.get_counters()
        assert counters["ticks"] == 2
        last = await st.last_tick()
        assert last["price"] == 1.2
        candle = await st.last_candle("EURUSD_otc", 60)
        assert candle["close"] == 1.2


@pytest.mark.asyncio
async def test_duplicate_ticks_are_ignored(tmp_path):
    async with Storage(tmp_path / "db.sqlite3") as st:
        await st.insert_tick("X", 10, 1.0)
        await st.insert_tick("X", 10, 1.0)
        assert await st.count("ticks") == 1


@pytest.mark.asyncio
async def test_candle_upsert_updates_in_place(tmp_path):
    async with Storage(tmp_path / "db.sqlite3") as st:
        row = {
            "symbol": "X", "tf": 60, "time": 60,
            "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0,
            "volume": 1, "tick_count": 1, "closed": 0,
            "source": "own_sse", "received_at": 1.0,
        }
        await st.upsert_candles([row])
        row2 = dict(row, close=2.0, high=2.0, closed=1)
        await st.upsert_candles([row2])
        assert await st.count("candles") == 1
        candle = await st.last_candle("X", 60)
        assert candle["close"] == 2.0
        assert candle["closed"] == 1


@pytest.mark.asyncio
async def test_health_and_prune(tmp_path):
    async with Storage(tmp_path / "db.sqlite3") as st:
        await st.record_health("collector", "ok", latency_ms=12.5, detail={"x": 1})
        health = await st.recent_health()
        assert health[0]["component"] == "collector"
        await st.insert_tick("X", 1, 1.0, received_at=0.0)
        deleted = await st.prune(tick_days=1, candle_days=1)
        assert deleted["ticks"] == 1
