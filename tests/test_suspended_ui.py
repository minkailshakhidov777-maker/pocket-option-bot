"""Честный текст при закрытом доступе к API (HTTP 402)."""

import pytest

from otcbot.config import Config
from otcbot.tg_ui import UserState, render_start, render_status_card


def _cfg() -> Config:
    return Config()


def _state() -> UserState:
    return UserState(pair="EURUSD_otc", timeframe=300)


def test_start_mentions_suspension():
    text = render_start(_state(), _cfg(), suspended=True)
    assert "HTTP 402" in text
    assert "Lite" in text


def test_start_without_suspension_has_no_banner():
    text = render_start(_state(), _cfg(), suspended=False)
    assert "HTTP 402" not in text


def test_status_card_shows_suspension():
    text = render_status_card(_state(), _cfg(), mode="poll", suspended=True)
    assert "HTTP 402" in text


def test_status_card_free_mode_promises_next_poll():
    text = render_status_card(_state(), _cfg(), mode="poll", next_poll_min=270, suspended=False)
    assert "270 мин" in text
