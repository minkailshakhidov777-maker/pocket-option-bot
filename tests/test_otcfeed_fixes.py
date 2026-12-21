"""Регрессии, найденные на живых данных OTCFeed.

1. ``OtcfeedProvider.fetch_usage`` возвращал корутину без ``await`` -
   квота молча не обновлялась.
2. ``build_levels`` обращался к отсутствующему ключу ``price`` в кластере
   (в кластере лежит ``price_sum``/``count``) и падал с ``KeyError``.
"""

from __future__ import annotations

import pytest

from otcbot.levels import build_levels
from otcbot.providers import OtcfeedProvider


def _bars(count: int = 120) -> list[dict]:
    bars = []
    price = 1.07350
    for i in range(count):
        drift = 0.00012 if i % 7 < 4 else -0.00012
        price += drift
        bars.append(
            {
                "time": 1797880000 + i * 60,
                "open": price - 0.00005,
                "high": price + 0.00035,
                "low": price - 0.00035,
                "close": price,
                "volume": 0.0,
                "complete": True,
            }
        )
    return bars


def test_build_levels_does_not_raise_keyerror():
    levels = build_levels(_bars())
    assert levels
    assert all(isinstance(lv.price, float) for lv in levels)
    assert {lv.kind for lv in levels} <= {"support", "resistance"}


@pytest.mark.asyncio
async def test_provider_fetch_usage_is_awaited(monkeypatch):
    provider = OtcfeedProvider.__new__(OtcfeedProvider)

    class _Client:
        async def fetch_usage(self):
            return {
                "plan": "free",
                "requests": {"used": 7, "quota": 2000, "remaining": 1993},
            }

    provider.client = _Client()
    usage = await provider.fetch_usage()
    assert usage["requests"]["used"] == 7
    assert usage["requests"]["quota"] == 2000


def test_parse_usage_reads_nested_requests_block():
    from otcbot.quota import parse_usage

    state = parse_usage(
        {"plan": "free", "requests": {"used": 7, "quota": 2000, "remaining": 1993}}
    )
    assert state.used == 7
    assert state.limit == 2000
    assert state.known
