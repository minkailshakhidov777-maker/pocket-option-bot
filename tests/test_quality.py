"""Tests for delay measurement, staleness and gap detection."""

from __future__ import annotations

import time

from otcbot.quality import DelayTracker, gap_report, is_stale, tick_delay


def test_tick_delay_accounts_for_broker_clock_offset():
    # event time is broker clock (UTC+2); received_at is real UTC
    received_at = 1_700_000_000.0
    event_time = 1_700_000_000 - 7200 - 2  # broker stamped 2 s ago
    assert abs(tick_delay(received_at, event_time) - 2.0) < 1e-9


def test_tick_delay_without_offset():
    received_at = 1_700_000_000.0
    event_time = 1_700_000_000 - 5
    assert abs(tick_delay(received_at, event_time, utc_offset=0) - 5.0) < 1e-9


def test_delay_tracker_statistics():
    tracker = DelayTracker(window=10)
    for i in range(5):
        tracker.add(1000.0 + i, 1000 - 7200)  # delays 0,1,2,3,4
    stats = tracker.stats
    assert stats.samples == 5
    assert stats.last_delay == 4
    assert stats.median == 2
    assert stats.p95 >= stats.median
    assert stats.max == 4
    assert tracker.rtt_estimate == 0


def test_is_stale():
    now = time.time()
    assert is_stale(None, now, threshold_sec=60) is True
    assert is_stale(int(now - 7200 - 10), now, threshold_sec=60) is False
    assert is_stale(int(now - 7200 - 120), now, threshold_sec=60) is True


def test_gap_report():
    report = gap_report([0, 60, 120, 300], 60)
    assert report["bars"] == 4
    assert report["missing_bars"] == 2
    assert report["coverage"] is not None
    assert report["first_bar"] == 0
    assert report["last_bar"] == 300
