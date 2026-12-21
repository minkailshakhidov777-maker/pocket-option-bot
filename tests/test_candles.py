"""Unit tests for the tick -> candle aggregation."""

from __future__ import annotations

import pytest

from otcbot.candles import CandleAggregator, align_bar, candles_from_ticks, detect_gaps


def test_align_bar_boundaries():
    assert align_bar(0, 60) == 0
    assert align_bar(59, 60) == 0
    assert align_bar(60, 60) == 60
    assert align_bar(599, 300) == 300
    assert align_bar(600, 300) == 600
    assert align_bar(3599, 900) == 2700
    assert align_bar(3600, 900) == 3600


def test_single_bar_ohlc_and_volume():
    agg = CandleAggregator([60])
    for i, price in enumerate([1.0, 1.2, 0.9, 1.1]):
        agg.add_tick("X", 1000 + i, price)
    candles = agg.flush()
    assert len(candles) == 1
    c = candles[0]
    assert (c.open, c.high, c.low, c.close) == (1.0, 1.2, 0.9, 1.1)
    assert c.volume == 4
    assert c.tick_count == 4
    assert c.time == 960  # 1000 // 60 * 60
    assert c.closed is True


def test_bar_closes_when_next_bar_tick_arrives():
    agg = CandleAggregator([60])
    agg.add_tick("X", 1000, 1.0)
    res = agg.add_tick("X", 1060, 2.0)
    assert len(res.closed_candles) == 1
    closed = res.closed_candles[0]
    assert closed.time == 960
    assert closed.close == 1.0
    assert closed.closed is True
    # the new bar is open
    current = agg.current_candles()
    assert len(current) == 1
    assert current[0].time == 1020
    assert current[0].closed is False
    assert current[0].open == 2.0


def test_multiple_timeframes_share_ticks():
    agg = CandleAggregator([60, 300])
    agg.add_tick("X", 1000, 1.0)
    agg.add_tick("X", 1060, 2.0)
    res = agg.add_tick("X", 1300, 3.0)
    closed = {c.tf: c for c in res.closed_candles}
    assert set(closed) == {60, 300}
    assert closed[60].time == 1020
    assert closed[300].time == 900
    assert closed[300].open == 1.0
    assert closed[300].close == 2.0
    assert closed[300].tick_count == 2


def test_duplicate_ticks_do_not_inflate_volume():
    agg = CandleAggregator([60])
    agg.add_tick("X", 1000, 1.0)
    res = agg.add_tick("X", 1000, 1.0)
    assert res.duplicates == 1
    agg.add_tick("X", 1001, 1.1)
    candle = agg.flush()[0]
    assert candle.tick_count == 2
    assert candle.volume == 2


def test_late_tick_is_counted_not_applied():
    agg = CandleAggregator([60])
    agg.add_tick("X", 1100, 1.0)
    res = agg.add_tick("X", 1050, 5.0)  # late, previous bar
    assert res.late_ticks == 1
    candle = agg.flush()[0]
    assert candle.high == 1.0
    assert candle.low == 1.0


def test_gap_between_bars_is_detected():
    agg = CandleAggregator([60])
    agg.add_tick("X", 1000, 1.0)
    res = agg.add_tick("X", 1300, 2.0)  # bars 1020,1080,1140,1200 are missing
    assert res.gaps == 4
    assert agg.gaps == 4


@pytest.mark.parametrize("tf", [60, 120, 180, 300, 900])
def test_bar_alignment_for_all_timeframes(tf):
    ticks = [(tf * 3 + i, 1.0 + i * 0.0001) for i in range(10)]
    candles = candles_from_ticks(ticks, tf)
    for candle in candles:
        assert candle.time % tf == 0
        assert candle.closed


def test_detect_gaps_helper():
    assert detect_gaps([0, 60, 120, 300], 60) == [180, 240]
    assert detect_gaps([0, 60], 60) == []
