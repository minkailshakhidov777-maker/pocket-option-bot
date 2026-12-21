from __future__ import annotations

import os

import pytest

from otcbot.config import Config
from otcbot.preflight import mask, run_preflight


def test_mask_never_shows_the_value():
    secret = "otc_live_supersecretvalue123"
    out = mask(secret)
    assert "supersecret" not in out
    assert out.startswith("otc_live")
    assert "len=" in out


def test_mask_missing():
    assert mask(None) == "MISSING"
    assert mask("") == "MISSING"


def test_preflight_reports_missing_secrets(monkeypatch):
    monkeypatch.delenv("OTCHARTS_API_KEY", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    cfg = Config()
    cfg.api_key = None
    cfg.telegram_token = None
    report = run_preflight(cfg)
    names = [c.name for c in report.checks]
    assert "OTCHARTS_API_KEY present" in names
    assert "TELEGRAM_BOT_TOKEN present" in names
    assert not report.ok
    text = report.render()
    assert "MISSING" in text
    assert "Secret values are never printed here." in text


def test_preflight_passes_with_secrets_present(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "db.sqlite3"))
    cfg = Config()
    cfg.api_key = "otc_live_" + "x" * 20
    cfg.telegram_token = "123456789:" + "y" * 30
    cfg.symbols = ["EURUSD_otc"]
    report = run_preflight(cfg)
    assert report.ok
    text = report.render()
    assert "otc_live" in text
    assert "x" * 20 not in text
    assert "y" * 30 not in text
