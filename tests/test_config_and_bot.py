"""Tests for configuration handling and the Telegram text rendering."""

from __future__ import annotations

from otcbot.config import load_config
from otcbot.telegram_app import parse_tf, render_candles, render_db, render_status
from otcbot.quality import HealthSnapshot


def test_defaults_are_free_tier_poll_mode():
    cfg = load_config(env={"OTCHARTS_API_KEY": "", "TELEGRAM_BOT_TOKEN": "", "MODE": ""})
    assert cfg.mode == "poll"
    assert cfg.symbols == ["EURUSD_otc"]
    assert cfg.timeframes == [60, 120, 180, 300, 900]
    assert cfg.offline is True
    assert cfg.poll_timeframes == [60]


def test_env_overrides():
    cfg = load_config(
        env={
            "OTCHARTS_API_KEY": "otc_live_x",
            "MODE": "sse",
            "SYMBOL": "EURUSD_otc,GBPUSD_otc",
            "TF": "60,300",
            "POLL_INTERVAL_SEC": "30",
        }
    )
    assert cfg.has_api_key
    assert cfg.mode == "sse"
    assert cfg.symbols == ["EURUSD_otc", "GBPUSD_otc"]
    assert cfg.timeframes == [60, 300]
    assert cfg.poll_interval_sec == 30


def test_invalid_mode_falls_back_to_poll():
    cfg = load_config(env={"MODE": "weird"})
    assert cfg.mode == "poll"


def test_parse_tf():
    assert parse_tf("m1") == 60
    assert parse_tf("M15") == 900
    assert parse_tf("300") == 300
    assert parse_tf("nope") is None
    assert parse_tf(None) is None


def test_render_helpers_do_not_crash():
    snap = HealthSnapshot(mode="poll", venue="otc", symbols=["EURUSD_otc"])
    assert "otcbot status" in render_status(None, snap)  # type: ignore[arg-type]
    assert "database" in render_db(snap)
    rows = [
        {"time": 60, "open": 1.0, "high": 1.2, "low": 0.9, "close": 1.1, "volume": 3, "source": "own_sse"}
    ]
    text = render_candles(rows, "EURUSD_otc", 60)
    assert "M1" in text
    assert "own_sse" in text
