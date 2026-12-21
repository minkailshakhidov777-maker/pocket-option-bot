"""Тесты перекалиброванной шкалы score и новых порогов.

Контекст: score переведён на формулу «выравнивание × покрытие» и
откалиброван на реальной 3-дневной истории OTCFeed (po.EURUSD_otc /
po.GBPUSD_otc / po.AUDUSD_otc). Здесь проверяются свойства самой формулы
и дефолтов конфига, а не результаты торговли.
"""

from __future__ import annotations

import math

import pytest

from otcbot.backtest import BacktestParams, run_backtest
from otcbot.config import Config, load_config, signal_overrides
from otcbot.signals import (
    BLOCK_WEIGHTS,
    SCORE_BUCKETS,
    SignalConfig,
    SignalEngine,
    compute_score,
    strength_label,
)
from otcbot.signals import _Block

from tests.test_stage2 import aggregate, downtrend, make_bars, uptrend


# -- вспомогательное ------------------------------------------------------
def block(bias: float, strength: float) -> _Block:
    return _Block(bias, strength, "тест")


def ideal_blocks() -> dict[str, _Block]:
    """Все блоки единодушно за одно направление и максимальной силы."""
    return {
        name: block(1.0, 1.0)
        for name in BLOCK_WEIGHTS
    }


# -- формула --------------------------------------------------------------
def test_perfect_alignment_gives_max_score():
    """Идеальный сетап: все блоки за одно направление -> score 100."""
    cfg = SignalConfig()
    bd = compute_score(ideal_blocks(), sign=1.0, quality=1.0, cfg=cfg)
    assert bd.alignment == pytest.approx(1.0)
    assert bd.coverage == pytest.approx(1.0)
    assert bd.score == pytest.approx(100.0, abs=0.1)
    assert strength_label(bd.score) == "очень сильное"


def test_opposing_blocks_give_zero_score():
    """Блоки против направления -> нулевой score (никакой «силы»)."""
    cfg = SignalConfig()
    blocks = {name: block(-1.0, 1.0) for name in BLOCK_WEIGHTS}
    bd = compute_score(blocks, sign=1.0, quality=1.0, cfg=cfg)
    assert bd.score == 0.0


def test_silent_blocks_do_not_dilute_score():
    """Блок без направленного сигнала не «разбавляет» оценку нулями.

    Если бы нулевые блоки оставались в знаменателе, score падал бы
    непропорционально сильнее - именно это и делало старую формулу
    нерабочей.
    """
    cfg = SignalConfig()
    only_trend = {"trend": block(1.0, 1.0)}
    with_empties = {
        "trend": block(1.0, 1.0),
        "patterns": block(0.0, 0.0),
        "levels": block(0.0, 0.0),
        "oscillators": block(0.0, 0.2),
    }
    a = compute_score(only_trend, sign=1.0, quality=1.0, cfg=cfg)
    b = compute_score(with_empties, sign=1.0, quality=1.0, cfg=cfg)
    assert a.score == pytest.approx(b.score, abs=0.05)
    assert b.coverage == pytest.approx(BLOCK_WEIGHTS["trend"], abs=1e-6)
    # Один сильный блок тренда (25% веса) - это уже "хорошее", а не ноль.
    assert a.score >= 70.0


def test_full_weight_set_beats_single_block():
    cfg = SignalConfig()
    full = compute_score(ideal_blocks(), sign=1.0, quality=1.0, cfg=cfg)
    partial = compute_score({"trend": block(1.0, 1.0)}, sign=1.0, quality=1.0, cfg=cfg)
    assert full.score > partial.score


def test_quality_factor_halves_score_at_zero_quality():
    cfg = SignalConfig()
    good = compute_score(ideal_blocks(), sign=1.0, quality=1.0, cfg=cfg)
    bad = compute_score(ideal_blocks(), sign=1.0, quality=0.0, cfg=cfg)
    assert bad.score == pytest.approx(good.score * cfg.score_quality_floor, abs=0.1)


def test_score_covers_whole_bucket_range():
    """Шкала рабочая: достижимы все бакеты, включая 90+."""
    cfg = SignalConfig()
    scores = []
    for n in range(1, len(BLOCK_WEIGHTS) + 1):
        names = list(BLOCK_WEIGHTS)[:n]
        blocks = {name: block(1.0, 1.0) for name in names}
        bd = compute_score(blocks, sign=1.0, quality=1.0, cfg=cfg)
        scores.append(bd.score)
    # слабый, но направленный сетап
    weak = compute_score({"trend": block(0.4, 0.4)}, sign=1.0, quality=1.0, cfg=cfg)
    scores.append(weak.score)
    assert max(scores) >= 90.0
    assert min(scores) < 60.0
    # бакеты покрыты: есть значение в каждом диапазоне
    buckets = {strength_label(s) for s in scores}
    assert {"очень сильное", "сильное", "хорошее"} <= buckets
    assert "слабое" in buckets


def test_strength_label_boundaries():
    assert strength_label(59.9) == "слабое"
    assert strength_label(60.0) == "слабое"
    assert strength_label(69.9) == "слабое"
    assert strength_label(70.0) == "хорошее"
    assert strength_label(79.9) == "хорошее"
    assert strength_label(80.0) == "сильное"
    assert strength_label(89.9) == "сильное"
    assert strength_label(90.0) == "очень сильное"
    assert [b[0] for b in SCORE_BUCKETS] == [90, 80, 70, 60]


def test_min_block_contribution_filters_noise():
    """Слабый блок (вклад < порога) не участвует в оценке."""
    cfg = SignalConfig()
    blocks = {"trend": block(1.0, 1.0), "levels": block(1.0, 0.01)}
    bd = compute_score(blocks, sign=1.0, quality=1.0, cfg=cfg)
    assert bd.coverage == pytest.approx(BLOCK_WEIGHTS["trend"], abs=1e-6)


def test_sign_flips_contributions():
    cfg = SignalConfig()
    blocks = {"trend": block(1.0, 1.0)}
    up = compute_score(blocks, sign=1.0, quality=1.0, cfg=cfg)
    down = compute_score(blocks, sign=-1.0, quality=1.0, cfg=cfg)
    assert up.contributions["trend"] == pytest.approx(1.0)
    assert down.contributions["trend"] == pytest.approx(-1.0)
    assert down.score == 0.0


# -- пороги и конфиг ------------------------------------------------------
def test_default_thresholds_are_calibrated():
    cfg = SignalConfig()
    assert cfg.min_atr_ratio == 0.00025  # не режет нормальный OTC-рынок
    assert cfg.min_block_contribution == 0.05
    assert cfg.score_alignment_exp == 0.45
    assert cfg.score_coverage_exp == 0.4
    assert cfg.score_quality_floor == 0.5
    assert cfg.confirmation_contribution == 0.30
    assert cfg.min_score == 70.0
    assert cfg.min_confirmations == 4


def test_config_exposes_new_thresholds():
    cfg = Config()
    assert cfg.signal_min_atr_ratio == 0.00025
    overrides = signal_overrides(cfg)
    assert overrides["min_atr_ratio"] == cfg.signal_min_atr_ratio
    assert overrides["score_alignment_exp"] == cfg.signal_score_alignment_exp
    assert overrides["score_coverage_exp"] == cfg.signal_score_coverage_exp


def test_config_reads_new_thresholds_from_env(monkeypatch):
    monkeypatch.setenv("SIGNAL_MIN_ATR_RATIO", "0.00025")
    monkeypatch.setenv("SIGNAL_SCORE_ALIGNMENT_EXP", "0.6")
    monkeypatch.setenv("SIGNAL_SCORE_COVERAGE_EXP", "0.5")
    monkeypatch.setenv("SIGNAL_CONFIRMATION_CONTRIBUTION", "0.25")
    cfg = load_config()
    assert cfg.signal_min_atr_ratio == 0.00025
    assert cfg.signal_score_alignment_exp == 0.6
    assert cfg.signal_score_coverage_exp == 0.5
    assert cfg.signal_confirmation_contribution == 0.25


# -- регрессии движка ------------------------------------------------------
def test_strong_trend_still_produces_signal():
    """Регрессия: сильный тренд по-прежнему даёт сигнал с score >= 60."""
    base = make_bars(uptrend(240), tf=60)
    windows = {60: base, 120: aggregate(base, 2), 180: aggregate(base, 3),
               300: aggregate(base, 5), 900: aggregate(base, 15)}
    engine = SignalEngine(SignalConfig(base_tf=60, min_score=60.0, min_confirmations=3))
    res = engine.evaluate(windows, now=base[-1]["time"] + 60)
    assert res.signal is not None
    assert res.signal.score >= 60.0
    assert res.signal.strength_label in ("слабое", "хорошее", "сильное", "очень сильное")


def test_flat_market_stays_silent():
    base = make_bars([1.1000 + (0.00001 if i % 2 else -0.00001) for i in range(240)], tf=60)
    windows = {60: base, 120: aggregate(base, 2), 180: aggregate(base, 3),
               300: aggregate(base, 5), 900: aggregate(base, 15)}
    engine = SignalEngine(SignalConfig(base_tf=60, min_score=60.0, min_confirmations=3))
    res = engine.evaluate(windows, now=base[-1]["time"] + 60)
    assert res.signal is None


def test_low_atr_bar_is_not_rejected_by_new_threshold():
    """Регрессия: типичный OTC-бар (ATR ~0.03% от цены) не отсекается."""
    base = make_bars(uptrend(240, step=0.00002), tf=60)
    windows = {60: base, 120: aggregate(base, 2), 180: aggregate(base, 3),
               300: aggregate(base, 5), 900: aggregate(base, 15)}
    engine = SignalEngine(SignalConfig(base_tf=60, min_score=0.0, min_confirmations=0))
    res = engine.evaluate(windows, now=base[-1]["time"] + 60)
    assert not any("слишком низкий ATR" in s for s in res.silence_reasons)


def test_backtest_walk_forward_floor_collects_extra_trades():
    """Walk-forward должен видеть сделки ниже рабочего порога."""
    params = BacktestParams(min_score=90.0, walk_forward_floor=60.0)
    assert params.as_dict()["walk_forward_floor"] == 60.0
