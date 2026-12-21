"""Тесты этапа 2: индикаторы, сигналы, бэктест, хранилище, Lite-режим.

Важно: все расчёты на синтетических рядах - это ЮНИТ-тесты на известных
значениях, а не «результаты торговли».
"""

from __future__ import annotations

import math

import pytest

from otcbot import indicators as ind
from otcbot.backtest import BacktestParams, calibrate, run_backtest, summarize
from otcbot.live import PLAN_FREE, PLAN_LITE, choose_mode, detect_plan
from otcbot.payout import NO_PAYOUT_TEXT, breakeven_winrate, profitability
from otcbot.quota import parse_usage, should_pause
from otcbot.signals import SignalConfig, SignalEngine
from otcbot.storage import Storage


# -- вспомогательные построения -------------------------------------------
def make_bars(closes, tf=300, start=1_700_000_000):
    """Свечи из ряда закрытий (open = предыдущее закрытие)."""
    bars = []
    prev = closes[0]
    for i, close in enumerate(closes):
        high = max(prev, close) * 1.0002
        low = min(prev, close) * 0.9998
        bars.append(
            {
                "time": start + i * tf,
                "open": prev,
                "high": high,
                "low": low,
                "close": close,
                "closed": 1,
            }
        )
        prev = close
    return bars


def aggregate(bars, group):
    """Свести бары в группы (для старших ТФ)."""
    out = []
    for i in range(0, len(bars) - group + 1, group):
        chunk = bars[i : i + group]
        out.append(
            {
                "time": chunk[0]["time"],
                "open": chunk[0]["open"],
                "high": max(c["high"] for c in chunk),
                "low": min(c["low"] for c in chunk),
                "close": chunk[-1]["close"],
                "closed": 1,
            }
        )
    return out


def uptrend(n=200, step=0.001, start=1.10):
    return [start + i * step for i in range(n)]


def downtrend(n=200, step=0.001, start=1.30):
    return [start - i * step for i in range(n)]


# -- индикаторы -----------------------------------------------------------
def test_ema_matches_manual_recursion():
    # EMA стартует со SMA первых 3 значений, дальше alpha = 2/(3+1) = 0.5
    values = [1.0, 2.0, 3.0, 4.0, 5.0]
    out = ind.ema(values, 3)
    assert out[0] is None and out[1] is None
    assert out[2] == pytest.approx(2.0)
    assert out[3] == pytest.approx(3.0)
    assert out[4] == pytest.approx(4.0)


def test_rsi_wilder_classic_example():
    # классический пример Уайлдера: 14 период, значения ~ 70.46
    closes = [
        44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84,
        46.08, 45.89, 46.03, 45.61, 46.28, 46.28,
    ]
    out = ind.rsi(closes, 14)
    assert out[13] is None
    assert out[14] == pytest.approx(70.46413502109705, abs=1e-6)


def test_atr_wilder_and_bollinger_values():
    closes = [10.0 + i * 0.5 for i in range(30)]
    bars = make_bars(closes, tf=60)
    atr_series = ind.atr([b["high"] for b in bars], [b["low"] for b in bars], closes, 14)
    assert atr_series[13] is None
    assert atr_series[14] is not None
    bb = ind.bollinger(closes, 20, 2.0)
    assert bb[18] is None
    point = bb[19]
    window = closes[:20]
    mid = sum(window) / 20
    var = sum((c - mid) ** 2 for c in window) / 20
    assert point.mid == pytest.approx(mid)
    assert point.upper == pytest.approx(mid + 2 * math.sqrt(var))
    assert point.lower == pytest.approx(mid - 2 * math.sqrt(var))
    assert point.width_pct == pytest.approx((point.upper - point.lower) / mid * 100)


def test_macd_and_stochastic_shapes():
    closes = uptrend(120)
    macd_series = ind.macd(closes)
    point = macd_series[-1]
    assert point is not None
    assert point.hist == pytest.approx(point.macd - point.signal)
    bars = make_bars(closes, tf=60)
    stoch = ind.stochastic([b["high"] for b in bars], [b["low"] for b in bars], closes, 14, 3)
    assert stoch[-1] is not None
    assert 0 <= stoch[-1].k <= 100
    assert 0 <= stoch[-1].d <= 100


def test_indicators_return_none_not_nan():
    out = ind.rsi([1.0, 2.0, 3.0], 14)
    assert len(out) == 3
    assert all(v is None for v in out)
    assert not any(isinstance(v, float) and math.isnan(v) for v in out if v is not None)


def test_linreg_slope_and_r2():
    closes = [1.0 + 0.5 * i for i in range(20)]
    point = ind.linreg(closes)
    assert point.slope == pytest.approx(0.5, abs=1e-9)
    assert point.r2 == pytest.approx(1.0, abs=1e-9)


# -- сигналы ---------------------------------------------------------------
def _engine(**kwargs):
    cfg = SignalConfig(
        pair="EURUSD_otc",
        base_tf=kwargs.pop("base_tf", 300),
        timeframes=kwargs.pop("timeframes", (300, 900)),
        min_confirmations=kwargs.pop("min_confirmations", 3),
        min_score=kwargs.pop("min_score", 60.0),
        min_bars=kwargs.pop("min_bars", 60),
        poll_interval_sec=kwargs.pop("poll_interval_sec", 10**9),
        **kwargs,
    )
    return SignalEngine(cfg)


def _windows(bars, tf=300, group=3):
    return {tf: bars, tf * group: aggregate(bars, group)}


def test_flat_market_stays_silent():
    closes = [1.1000 + (0.00002 if i % 2 else -0.00002) for i in range(200)]
    bars = make_bars(closes)
    result = _engine().evaluate(_windows(bars), now=bars[-1]["time"] + 300)
    assert result.signal is None
    assert result.silence_reasons  # молчание объяснено
    joined = " ".join(result.silence_reasons)
    assert "флэт" in joined or "ATR" in joined or "score" in joined or "подтверждений" in joined


def test_strong_trend_produces_signal():
    bars = make_bars(uptrend(200))
    result = _engine().evaluate(_windows(bars), now=bars[-1]["time"] + 300)
    assert result.signal is not None, result.silence_reasons
    signal = result.signal
    assert signal.direction in ("BUY", "SELL")
    assert signal.score >= 60.0
    assert signal.confirmations
    assert signal.reasons
    assert signal.is_probability_calibrated is False


def test_indicator_conflict_stays_silent():
    # нисходящий тренд, затем резкий разворот вверх: бычьи и медвежьи блоки
    closes = downtrend(190) + [1.11 + 0.003 * i for i in range(10)]
    bars = make_bars(closes)
    result = _engine().evaluate(_windows(bars), now=bars[-1]["time"] + 300)
    assert result.signal is None
    assert any("конфликт" in r for r in result.silence_reasons)


def test_stale_data_stays_silent():
    bars = make_bars(uptrend(200))
    engine = _engine(poll_interval_sec=100)
    result = engine.evaluate(_windows(bars), now=bars[-1]["time"] + 300 + 10_000)
    assert result.signal is None
    assert any("устарели" in r for r in result.silence_reasons)


def test_no_lookahead_future_bars_do_not_change_signal():
    closes = uptrend(200)
    bars = make_bars(closes)
    engine = _engine()

    def signals_for(series_bars):
        out = {}
        for i in range(120, len(series_bars) - 1):
            window = {
                300: series_bars[: i + 1],
                900: aggregate(series_bars[: i + 1], 3),
            }
            now = series_bars[i]["time"] + 300
            res = engine.evaluate(window, now=now)
            if res.signal is not None:
                out[i] = (res.signal.direction, res.signal.score)
        return out

    original = signals_for(bars)
    # портим будущее: после индекса 150 цены меняются на 5%
    broken = [dict(b) for b in bars]
    for b in broken[151:]:
        b["close"] *= 1.05
        b["high"] *= 1.05
        b["low"] *= 1.05
    changed = signals_for(broken)
    for index, value in original.items():
        if index <= 150:
            assert changed.get(index) == value


# -- бэктест ---------------------------------------------------------------
def test_backtest_outcome_counter_matches_signals():
    # ЮНИТ-ТЕСТ на детерминированной серии, а не «результат торговли»
    bars = make_bars(uptrend(260, step=0.0008))
    windows = {300: bars, 900: aggregate(bars, 3)}
    params = BacktestParams(
        pair="EURUSD_otc",
        base_tf=300,
        expiry_bars=3,
        min_score=60.0,
        min_confirmations=3,
        timeframes=(300, 900),
    )
    result = run_backtest(windows, params)
    assert result.summary["signals"] == len(result.trades)
    stats = summarize(result.trades)
    assert stats["wins"] + stats["losses"] == stats["signals"]
    if stats["signals"]:
        assert stats["winrate"] == pytest.approx(stats["wins"] / stats["signals"])
        expected_pf = stats["wins"] / stats["losses"] if stats["losses"] else float("inf")
        assert stats["profit_factor"] == pytest.approx(expected_pf)


def test_calibration_refuses_small_samples():
    trades = []
    calibration = calibrate(trades)
    for row in calibration:
        assert row["winrate"] is None
        assert "недостаточно данных" in row["note"]


# -- хранилище -------------------------------------------------------------
@pytest.mark.asyncio
async def test_storage_signals_outcomes_and_stats(tmp_path):
    db = tmp_path / "t.sqlite3"
    storage = Storage(db)
    await storage.connect()
    signal = {
        "pair": "EURUSD_otc",
        "direction": "BUY",
        "entry_ts": 1_700_000_000,
        "expiry_ts": 1_700_000_900,
        "timeframe": 300,
        "score": 72.5,
        "strength_label": "хорошее",
        "confirmations": ["тренд: EMA9 > EMA21"],
        "reasons": ["тренд"],
        "components": {"trend": 80.0},
        "data_age_sec": 120.0,
        "data_source": "sse",
        "latency_ms": 850.0,
        "quote_age_ms": 400.0,
        "payout": 85.0,
    }
    sid = await storage.save_signal(signal)
    await storage.save_outcome(sid, "UP", 1.1000, 1.1050, 1_700_000_900)
    rows = await storage.list_signals(limit=10)
    assert len(rows) == 1
    assert rows[0]["data_source"] == "sse"
    assert rows[0]["latency_ms"] == pytest.approx(850.0)
    assert rows[0]["outcome"] == "UP"
    await storage.close()

    # повторное открытие базы - данные на месте
    storage2 = Storage(db)
    await storage2.connect()
    rows2 = await storage2.list_signals(limit=10)
    assert len(rows2) == 1
    stats = await storage2.stats_over(days=3650)
    assert stats["total"]["signals"] == 1
    assert stats["total"]["wins"] == 1
    assert stats["total"]["winrate"] == pytest.approx(1.0)
    assert stats["profitability"]["breakeven_winrate"] == pytest.approx(100 / 185)
    await storage2.close()


@pytest.mark.asyncio
async def test_latency_stats_recorded(tmp_path):
    storage = Storage(tmp_path / "l.sqlite3")
    await storage.connect()
    await storage.record_latency("tick_db", 12.0)
    await storage.record_latency("tick_db", 20.0)
    stats = await storage.latency_stats("tick_db")
    assert stats["count"] == 2
    assert stats["avg_ms"] == pytest.approx(16.0)
    await storage.close()


# -- Lite-режим: выбор режима, payout ------------------------------------
def test_detect_plan_and_choose_mode():
    assert detect_plan({"plan": "lite"}) == PLAN_LITE
    assert detect_plan({"data": {"plan": "free"}}) == PLAN_FREE
    assert detect_plan({"usage": {"limit": 7000}}) == PLAN_LITE
    assert choose_mode("auto", {"plan": "lite"}) == "sse"
    assert choose_mode("auto", {"plan": "free"}) == "poll"
    assert choose_mode("free", {"plan": "lite"}) == "poll"
    assert choose_mode("lite", {"plan": "free"}) == "poll"
    # Тариф известен как Lite - живой поток.
    assert choose_mode("lite", {"plan": "lite"}) == "sse"
    assert choose_mode("auto", {"usage": {"limit": 7000}}) == "sse"
    # Тариф не распознан, но usage отвечает - пробуем поток, отказ откатит на опрос.
    assert choose_mode("auto", {}) == "sse"
    # usage недоступен вовсе - безопасный режим опроса.
    assert choose_mode("auto", None) == "poll"
    assert choose_mode("lite", None) == "sse"


def test_breakeven_and_no_payout_note():
    assert breakeven_winrate(85) == pytest.approx(100 / 185)
    assert breakeven_winrate(0) is None
    assert breakeven_winrate(None) is None
    prof = profitability(10, 10, None)
    assert prof["profit_units"] is None
    assert prof["note"] == NO_PAYOUT_TEXT
    prof2 = profitability(10, 10, 85)
    assert prof2["profit_units"] == pytest.approx(10 * 85 - 10 * 100)
    assert prof2["breakeven_winrate"] == pytest.approx(100 / 185)


def test_quota_usage_parsing_and_pause():
    state = parse_usage({"used": 170, "limit": 200})
    assert state.used == 170 and state.limit == 200
    paused, note = should_pause(state, 0.8)
    assert paused and "160" not in note  # порог 80% уже пройден
    ok, _ = should_pause(parse_usage({"used": 10, "limit": 200}), 0.8)
    assert not ok
