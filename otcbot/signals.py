"""Сигнальное ядро: сбор блоков оценки, фильтры молчания, SignalEngine.

Важно
-----
``score`` - это технический балл соответствия (0..100), а НЕ вероятность
выигрыша. Вероятность появляется только после калибровки на истории
(см. :mod:`otcbot.backtest`).

Правило отсутствия lookahead: анализ выполняется только по закрытым барам,
а сам сигнал на баре ``t`` опирается на данные до закрытия бара ``t``.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Sequence

from . import indicators as ind
from .candles import tf_label
from .levels import Level, build_levels, distance_in_atr, nearest_level
from .patterns import Pattern, detect_patterns, dominant_direction

# Веса блоков оценки (сумма = 1).
BLOCK_WEIGHTS: dict[str, float] = {
    "trend": 0.25,
    "momentum": 0.15,
    "oscillators": 0.15,
    "volatility": 0.10,
    "patterns": 0.10,
    "levels": 0.10,
    "multitimeframe": 0.15,
}

SCORE_BUCKETS = ((90, "очень сильное"), (80, "сильное"), (70, "хорошее"), (60, "слабое"))


def strength_label(score: float) -> str:
    """Текстовая метка бакета score."""
    for threshold, label in SCORE_BUCKETS:
        if score >= threshold:
            return label
    return "слабое"


@dataclass
class SignalConfig:
    """Настройки сигнального ядра."""

    pair: str = "EURUSD_otc"
    base_tf: int = 300
    timeframes: tuple[int, ...] = (60, 120, 180, 300, 900)
    min_confirmations: int = 4
    min_score: float = 70.0
    expiry_bars: int = 3
    min_bars: int = 60
    poll_interval_sec: int = 16200
    max_data_age_sec: int | None = None  # по умолчанию 2 * poll_interval_sec
    flat_bb_percentile: float = 0.20
    # «Рынок без волатильности»: ширина полос Боллинджера меньше этого
    # числа ATR. На реальной OTC-истории Pocket Option отношение
    # ширина/ATR: медиана ~4.2, 5% квантиль ~2.4, поэтому порог 1.5
    # не отсекает ни одного реального бара, но отсекает вырожденный
    # рынок без разброса (см. README, раздел «Калибровка score»).
    flat_width_atr_ratio: float = 1.5
    atr_spike_k: float = 2.5
    # Минимальный ATR в долях цены. Для OTC-реальности Pocket Option
    # медианный ATR/цена на минутных барах ~0.00036 (1% квантиль ~0.00031),
    # поэтому прежний порог 0.0004 отсекал ~13% эпизодов истории и половину
    # минутных баров. Новый порог (0.00025) ниже 1% квантиля реальной
    # истории - на живых данных он не отсекает ни одного бара, но отсекает
    # вырожденный «мёртвый» рынок (см. README, раздел «Калибровка score»).
    min_atr_ratio: float = 0.00025
    # Порог вклада блока (0..1), ниже которого блок не считается
    # «участвующим» в оценке и не входит в знаменатель score.
    min_block_contribution: float = 0.05
    # Степень «покрытия» (доли веса, дающей направленный вклад) в score.
    score_coverage_exp: float = 0.4
    # Показатель степени выравнивания score: score ~ alignment**exp.
    score_alignment_exp: float = 0.45
    # Нижняя граница множителя качества данных: score * (floor + (1-floor)*q).
    score_quality_floor: float = 0.5
    # Порог вклада блока для попадания в список подтверждений.
    confirmation_contribution: float = 0.30
    utc_offset: int = 7200
    ema_periods: tuple[int, ...] = (9, 21, 50, 200)

    def age_limit(self) -> int:
        if self.max_data_age_sec is not None:
            return int(self.max_data_age_sec)
        return 2 * int(self.poll_interval_sec)


@dataclass
class Signal:
    """Итоговый сигнал."""

    pair: str
    direction: str  # "BUY" | "SELL"
    entry_ts: int
    expiry_ts: int
    timeframe: int
    score: float
    strength_label: str
    confirmations: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    components: dict[str, float] = field(default_factory=dict)
    is_probability_calibrated: bool = False
    data_age_sec: float | None = None
    entry_price: float | None = None
    # откуда данные: "poll" (REST, Free) или "sse" (Lite, живой поток)
    data_source: str = "poll"
    # задержка закрытия бара -> сигнал (мс), только для sse
    latency_ms: float | None = None
    # возраст последней котировки на момент сигнала (мс), только для sse
    quote_age_ms: float | None = None
    # payout инструмента (None на Free)
    payout: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "pair": self.pair,
            "direction": self.direction,
            "entry_ts": self.entry_ts,
            "expiry_ts": self.expiry_ts,
            "timeframe": self.timeframe,
            "score": self.score,
            "strength_label": self.strength_label,
            "confirmations": list(self.confirmations),
            "reasons": list(self.reasons),
            "components": dict(self.components),
            "is_probability_calibrated": self.is_probability_calibrated,
            "data_age_sec": self.data_age_sec,
            "entry_price": self.entry_price,
            "data_source": self.data_source,
            "latency_ms": self.latency_ms,
            "quote_age_ms": self.quote_age_ms,
            "payout": self.payout,
        }


@dataclass
class AnalysisResult:
    """Результат анализа: сигнал (или его отсутствие) и причины молчания."""

    signal: Signal | None
    silence_reasons: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def has_signal(self) -> bool:
        return self.signal is not None


def _clip(value: float, low: float = -1.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


@dataclass
class ScoreBreakdown:
    """Разложение технического score.

    * ``alignment`` - согласованность направленных вкладов блоков (0..1);
      это НЕ вероятность выигрыша, а мера того, насколько блоки единодушны
      и сильны в выбранном направлении;
    * ``coverage`` - доля суммарного веса блоков, давших направленный вклад
      (0..1): показывает, сколько независимых источников подтверждают
      направление;
    * ``contributions`` - подписанный вклад каждого блока (-1..1).
    """

    score: float
    alignment: float
    coverage: float
    contributions: dict[str, float]
    quality: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "score": self.score,
            "alignment": round(self.alignment, 3),
            "coverage": round(self.coverage, 3),
            "quality": round(self.quality, 3),
            "contributions": {k: round(v, 3) for k, v in self.contributions.items()},
        }


def compute_score(
    blocks: dict[str, Any],
    sign: float,
    quality: float = 1.0,
    cfg: SignalConfig | None = None,
) -> ScoreBreakdown:
    """Технический score (0..100) из блоков оценки.

    Формула (перекалибрована на реальной истории OTCFeed):

    ``e_b = clip(bias_b * sign, -1, 1) * strength_b`` - подписанный вклад
    блока ``b`` (положительный - за выбранное направление, отрицательный -
    против него).

    ``alignment = Σ w_b * e_b / Σ w_b`` - средневзвешенный вклад только по
    блокам-участникам (``|e_b| >= min_block_contribution``). Блоки, которые
    не дают направленного сигнала (нет паттерна, нет уровня), не «разбавляют»
    оценку нулями, а просто не участвуют.

    ``coverage = Σ w_b`` по блокам-участникам - доля веса, реально
    подтверждающего направление.

    ``raw = max(alignment, 0) * coverage**score_coverage_exp``

    ``score = 100 * raw**score_alignment_exp *
    (quality_floor + (1 - quality_floor) * quality)``

    Степени выравнивания и покрытия подобраны на реальной истории OTCFeed
    (3 дня, po.EURUSD_otc / po.GBPUSD_otc / po.AUDUSD_otc, base M1): при них
    шкала рабочая - значения 90+ достижимы, а медиана score (~54) не
    привязана к исходу сделки (см. README, раздел «Калибровка score»).

    Итог: score отражает СИЛУ технического соответствия (насколько сильны и
    единодушны блоки и сколько их реально работает), а не вероятность
    выигрыша. Фактическая успешность измеряется отдельно - бэктестом.
    """
    cfg = cfg or SignalConfig()
    contributions: dict[str, float] = {}
    for name, block in blocks.items():
        weight = BLOCK_WEIGHTS.get(name, 0.0)
        if weight <= 0:
            continue
        contributions[name] = _clip(block.bias * sign, -1.0, 1.0) * block.strength
    participating = {
        name: value
        for name, value in contributions.items()
        if abs(value) >= cfg.min_block_contribution
    }
    coverage = sum(BLOCK_WEIGHTS[name] for name in participating)
    if coverage > 0:
        alignment = sum(BLOCK_WEIGHTS[name] * value for name, value in participating.items()) / coverage
    else:
        alignment = 0.0
    quality_factor = cfg.score_quality_floor + (1.0 - cfg.score_quality_floor) * quality
    raw = max(alignment, 0.0) * (coverage ** cfg.score_coverage_exp)
    score = 100.0 * (raw ** cfg.score_alignment_exp) * quality_factor
    return ScoreBreakdown(
        score=round(score, 1),
        alignment=alignment,
        coverage=coverage,
        contributions=contributions,
        quality=quality,
    )


class SignalEngine:
    """Собирает сигнал из нескольких блоков оценки.

    Вход: словарь ``{таймфрейм: список закрытых свечей}``.
    """

    def __init__(self, cfg: SignalConfig | None = None) -> None:
        self.cfg = cfg or SignalConfig()

    # -- публичный API ----------------------------------------------------
    def evaluate(
        self,
        candles_by_tf: dict[int, Sequence[dict]],
        now: float | None = None,
    ) -> AnalysisResult:
        """Полный разбор: вердикт по базовому ТФ и причины молчания."""
        cfg = self.cfg
        now = time.time() if now is None else float(now)
        silence: list[str] = []
        base = list(candles_by_tf.get(cfg.base_tf) or [])
        base = [c for c in base if int(c.get("closed", 1))]
        if len(base) < cfg.min_bars:
            silence.append(
                f"недостаточно закрытых баров на {tf_label(cfg.base_tf)}: "
                f"{len(base)} < {cfg.min_bars}"
            )
            return AnalysisResult(signal=None, silence_reasons=silence)

        last = base[-1]
        bar_close_real = int(last["time"]) + cfg.base_tf - cfg.utc_offset
        data_age = max(0.0, now - bar_close_real)
        age_limit = cfg.age_limit()
        if data_age > age_limit:
            silence.append(
                f"данные устарели: последняя свеча закрылась {int(data_age)} сек назад "
                f"(порог {age_limit} сек) - ожидаем следующий цикл опроса"
            )
            return AnalysisResult(
                signal=None, silence_reasons=silence, details={"data_age_sec": data_age}
            )

        blocks, details = self._blocks(candles_by_tf, base, now=now)
        silence.extend(details.pop("silence", []))

        # -- конфликт индикаторов ---------------------------------------
        bull = sum(
            BLOCK_WEIGHTS[name] * abs(b.bias) * b.strength
            for name, b in blocks.items()
            if b.bias > 0
        )
        bear = sum(
            BLOCK_WEIGHTS[name] * abs(b.bias) * b.strength
            for name, b in blocks.items()
            if b.bias < 0
        )
        if bull >= 0.18 and bear >= 0.18:
            silence.append(
                f"конфликт индикаторов: бычьих блоков {bull:.2f}, медвежьих {bear:.2f}"
            )

        direction = "BUY" if bull > bear else "SELL"
        sign = 1.0 if direction == "BUY" else -1.0

        # -- правило: тренд не должен явно противоречить выбранному направлению ---
        trend = blocks.get("trend")
        if trend is not None and trend.bias * sign < -0.2:
            silence.append("тренд старших таймфреймов явно смотрит в другую сторону")

        # -- расчёт score ------------------------------------------------
        quality_block = blocks.get("quality")
        quality = quality_block.strength if quality_block is not None else 1.0
        breakdown = compute_score(blocks, sign, quality=quality, cfg=cfg)
        score = breakdown.score

        confirmations = []
        for name, block in blocks.items():
            contribution = breakdown.contributions.get(name)
            if contribution is None:
                continue
            if contribution >= cfg.confirmation_contribution and name != "quality":
                confirmations.append(f"{name}: {block.note}")

        reasons = [f"{name}: {block.note}" for name, block in blocks.items() if block.note]

        components = {name: round(block.score, 1) for name, block in blocks.items()}
        components["score"] = score
        components["quality"] = round(quality, 3)
        components["alignment"] = round(breakdown.alignment, 3)
        components["coverage"] = round(breakdown.coverage, 3)

        if len(confirmations) < cfg.min_confirmations:
            silence.append(
                f"недостаточно подтверждений: {len(confirmations)} < {cfg.min_confirmations}"
            )
        if score < cfg.min_score:
            silence.append(f"score {score} ниже порога {cfg.min_score}")

        if silence:
            return AnalysisResult(
                signal=None,
                silence_reasons=silence,
                details={**details, "components": components, "data_age_sec": data_age},
            )

        entry_ts = int(last["time"]) + cfg.base_tf
        expiry_ts = entry_ts + cfg.expiry_bars * cfg.base_tf
        signal = Signal(
            pair=cfg.pair,
            direction=direction,
            entry_ts=entry_ts,
            expiry_ts=expiry_ts,
            timeframe=cfg.base_tf,
            score=score,
            strength_label=strength_label(score),
            confirmations=confirmations,
            reasons=reasons,
            components=components,
            is_probability_calibrated=False,
            data_age_sec=data_age,
            entry_price=float(last["close"]),
        )
        return AnalysisResult(
            signal=signal,
            silence_reasons=[],
            details={**details, "components": components, "data_age_sec": data_age},
        )

    def analyze(
        self,
        candles_by_tf: dict[int, Sequence[dict]],
        now: float | None = None,
    ) -> Signal | None:
        """Только сигнал или None."""
        return self.evaluate(candles_by_tf, now=now).signal

    # -- блоки ------------------------------------------------------------
    def _blocks(
        self,
        candles_by_tf: dict[int, Sequence[dict]],
        base: Sequence[dict],
        now: float | None = None,
    ) -> tuple[dict[str, "_Block"], dict[str, Any]]:
        cfg = self.cfg
        blocks: dict[str, _Block] = {}
        silence: list[str] = []
        details: dict[str, Any] = {}

        closes = [float(c["close"]) for c in base]
        highs = [float(c["high"]) for c in base]
        lows = [float(c["low"]) for c in base]
        price = closes[-1]

        ema9 = ind.ema(closes, 9)
        ema21 = ind.ema(closes, 21)
        ema50 = ind.ema(closes, 50)
        ema200 = ind.ema(closes, 200)
        macd_series = ind.macd(closes)
        rsi_series = ind.rsi(closes, 14)
        stoch_series = ind.stochastic(highs, lows, closes, 14, 3)
        atr_series = ind.atr(highs, lows, closes, 14)
        bb_series = ind.bollinger(closes, 20, 2.0)
        trend = ind.linreg(closes[-60:]) if len(closes) >= 60 else ind.linreg(closes)

        atr_now = atr_series[-1]
        atr_values = [v for v in atr_series if v is not None]

        # -- тренд --------------------------------------------------------
        votes: list[float] = []
        notes: list[str] = []
        e9, e21, e50 = ema9[-1], ema21[-1], ema50[-1]
        e200 = ema200[-1]
        if e9 is not None and e21 is not None:
            votes.append(1.0 if e9 > e21 else -1.0)
            notes.append(f"EMA9 {'>' if e9 > e21 else '<'} EMA21")
        if e21 is not None and e50 is not None:
            votes.append(1.0 if e21 > e50 else -1.0)
            notes.append(f"EMA21 {'>' if e21 > e50 else '<'} EMA50")
        if e50 is not None and e200 is not None:
            votes.append(1.0 if e50 > e200 else -1.0)
            notes.append(f"EMA50 {'>' if e50 > e200 else '<'} EMA200")
        slope_bias = 0.0
        if trend is not None:
            scale = (atr_now or price * 0.001) or 1e-9
            slope_bias = _clip(trend.slope * 60.0 / scale, -1.0, 1.0)
            notes.append(f"наклон регрессии {trend.slope:.8f}/бар, R²={trend.r2:.2f}")
        if votes:
            vote_bias = sum(votes) / len(votes)
            r2 = trend.r2 if trend is not None else 0.0
            trend_strength = min(1.0, abs(vote_bias) * (0.55 + 0.45 * r2))
            bias = _clip(0.7 * vote_bias + 0.3 * slope_bias)
            blocks["trend"] = _Block(bias, trend_strength, "; ".join(notes))
        else:
            blocks["trend"] = _Block(0.0, 0.0, "недостаточно данных для EMA")

        # -- моментум -----------------------------------------------------
        macd_now = macd_series[-1]
        notes = []
        mom_bias = 0.0
        mom_strength = 0.0
        if macd_now is not None:
            hist = macd_now.hist
            prev = macd_series[-2] if len(macd_series) > 1 else None
            rising = prev is not None and hist > prev.hist
            mom_bias = 1.0 if hist > 0 else -1.0
            if rising:
                mom_bias = _clip(mom_bias * 1.2, -1.0, 1.0)
            notes.append(f"MACD hist {hist:.8f} ({'растёт' if rising else 'падает'})")
            mom_strength = 0.5
        impulse = 0.0
        if len(closes) >= 4 and atr_now:
            change = closes[-1] - closes[-4]
            impulse = _clip(change / (3 * atr_now))
            notes.append(f"импульс за 3 бара {change:.8f} = {impulse:.2f} ATR")
        if mom_bias:
            mom_bias = _clip(0.7 * mom_bias + 0.3 * impulse)
            mom_strength = min(1.0, 0.45 + 0.55 * abs(mom_bias))
        blocks["momentum"] = _Block(mom_bias, mom_strength, "; ".join(notes) or "нет данных")

        # -- осцилляторы --------------------------------------------------
        notes = []
        osc_biases: list[float] = []
        osc_strengths: list[float] = []
        rsi_now = rsi_series[-1]
        if rsi_now is not None:
            if rsi_now <= 35:
                osc_biases.append(1.0)
                osc_strengths.append(min(1.0, (35 - rsi_now) / 15))
            elif rsi_now >= 65:
                osc_biases.append(-1.0)
                osc_strengths.append(min(1.0, (rsi_now - 65) / 15))
            else:
                osc_biases.append(0.0)
                osc_strengths.append(0.2)
            notes.append(f"RSI(14)={rsi_now:.1f}")
        stoch_now = stoch_series[-1]
        if stoch_now is not None:
            if stoch_now.k < 20 and stoch_now.k < stoch_now.d:
                osc_biases.append(1.0)
                osc_strengths.append(min(1.0, (20 - stoch_now.k) / 20))
            elif stoch_now.k > 80 and stoch_now.k > stoch_now.d:
                osc_biases.append(-1.0)
                osc_strengths.append(min(1.0, (stoch_now.k - 80) / 20))
            else:
                osc_biases.append(0.0)
                osc_strengths.append(0.2)
            notes.append(f"Стохастик %K={stoch_now.k:.1f} %D={stoch_now.d:.1f}")
        if osc_biases:
            bias = sum(osc_biases) / len(osc_biases)
            strength = sum(osc_strengths) / len(osc_strengths)
            blocks["oscillators"] = _Block(bias, strength, "; ".join(notes))
        else:
            blocks["oscillators"] = _Block(0.0, 0.0, "нет данных")

        # -- полосы Боллинджера / волатильность ------------------------------
        notes = []
        bb_now = bb_series[-1]
        vol_bias = 0.0
        vol_strength = 0.0
        widths = [p.width_pct for p in bb_series if p is not None]
        widths_abs = [p.width_abs for p in bb_series if p is not None]
        if bb_now is not None:
            pos = 0.0
            if price >= bb_now.upper:
                pos = 1.0
            elif price <= bb_now.lower:
                pos = -1.0
            elif bb_now.upper != bb_now.lower:
                pos = _clip((price - bb_now.mid) / (bb_now.upper - bb_now.mid))
            vol_bias = pos
            vol_strength = min(1.0, 0.35 + 0.65 * abs(pos))
            notes.append(f"BB width {bb_now.width_pct:.3f}%, цена {'выше' if pos > 0 else 'ниже'} средней")
            if widths:
                # для оценки «флэта» берём абсолютную ширину полос: в сильном
                # тренде относительная ширина падает сама по себе и не означает
                # флэт
                rank = ind.percentile_rank(widths_abs[:-1] or widths_abs, bb_now.width_abs)
                details["bb_width_rank"] = rank
                if rank is not None and rank <= cfg.flat_bb_percentile:
                    silence.append(
                        f"рынок во флэте: ширина полос Боллинджера в нижних {int(rank * 100)}% "
                        f"своей истории (порог {int(cfg.flat_bb_percentile * 100)}%)"
                    )
        blocks["volatility"] = _Block(vol_bias, vol_strength, "; ".join(notes) or "нет данных")

        # -- рынок без разброса (ширина полос уже ATR) ---------------------
        if bb_now is not None and atr_now:
            dispersion = bb_now.width_abs / atr_now
            details["bb_width_atr"] = dispersion
            if dispersion < cfg.flat_width_atr_ratio:
                silence.append(
                    f"рынок без волатильности: ширина полос Боллинджера {dispersion:.2f} x ATR "
                    f"(порог {cfg.flat_width_atr_ratio})"
                )

        # -- аномальная волатильность / низкий ATR -------------------------
        if atr_now is not None and atr_values:
            med = ind.median(atr_values)
            ratio = atr_now / price if price else 0.0
            details["atr"] = atr_now
            details["atr_median"] = med
            if med and atr_now > cfg.atr_spike_k * med:
                silence.append(
                    f"аномальная волатильность: ATR {atr_now:.8f} > {cfg.atr_spike_k} x медианы {med:.8f}"
                )
            if ratio < cfg.min_atr_ratio:
                silence.append(f"слишком низкий ATR: {atr_now:.8f} ({ratio * 100:.5f}% от цены)")

        # -- паттерны свечей -------------------------------------------------
        patterns = detect_patterns(base)
        pat_dir, pat_strength = dominant_direction(patterns)
        pat_note = ", ".join(f"{p.name} ({p.direction})" for p in patterns) or "паттернов нет"
        pat_bias = 0.0
        if pat_dir == "bullish":
            pat_bias = pat_strength
        elif pat_dir == "bearish":
            pat_bias = -pat_strength
        blocks["patterns"] = _Block(pat_bias, pat_strength if patterns else 0.0, pat_note)
        details["patterns"] = [p.as_dict() for p in patterns]

        # -- уровни ------------------------------------------------------------
        levels = build_levels(base, atr_value=atr_now)
        details["levels"] = [lv.as_dict() for lv in levels[:8]]
        support = nearest_level(levels, price, kind="support")
        resistance = nearest_level(levels, price, kind="resistance")
        lvl_bias = 0.0
        lvl_strength = 0.0
        notes = []
        if support is not None:
            d = distance_in_atr(price, support.price, atr_now)
            notes.append(f"поддержка {support.price:.5f} (касаний {support.touches}, {d:.2f} ATR)")
            if d is not None:
                lvl_bias += _clip(1.0 - d / 3.0) * support.strength
        if resistance is not None:
            d = distance_in_atr(price, resistance.price, atr_now)
            notes.append(f"сопротивление {resistance.price:.5f} (касаний {resistance.touches}, {d:.2f} ATR)")
            if d is not None:
                lvl_bias -= _clip(1.0 - d / 3.0) * resistance.strength
        lvl_bias = _clip(lvl_bias)
        lvl_strength = min(1.0, abs(lvl_bias)) if notes else 0.0
        blocks["levels"] = _Block(lvl_bias, lvl_strength, "; ".join(notes) or "уровни не найдены")

        # -- мультитаймфрейм ----------------------------------------------------
        notes = []
        biases: list[float] = []
        strengths: list[float] = []
        for tf in sorted(cfg.timeframes):
            if tf <= cfg.base_tf:
                continue
            bars = [c for c in (candles_by_tf.get(tf) or []) if int(c.get("closed", 1))]
            if len(bars) < 30:
                continue
            tf_closes = [float(c["close"]) for c in bars]
            tf_e9 = ind.ema(tf_closes, 9)
            tf_e21 = ind.ema(tf_closes, 21)
            tf_e50 = ind.ema(tf_closes, 50)
            tf_trend = ind.linreg(tf_closes[-60:])
            if tf_e9[-1] is None or tf_e21[-1] is None:
                continue
            vote = 1.0 if tf_e9[-1] > tf_e21[-1] else -1.0
            if tf_e50[-1] is not None:
                vote = 0.7 * vote + 0.3 * (1.0 if tf_e21[-1] > tf_e50[-1] else -1.0)
            r2 = tf_trend.r2 if tf_trend is not None else 0.0
            biases.append(vote)
            strengths.append(0.45 + 0.55 * r2)
            notes.append(f"{tf_label(tf)}: EMA9 {'>' if tf_e9[-1] > tf_e21[-1] else '<'} EMA21")
        if biases:
            mtf_bias = sum(biases) / len(biases)
            mtf_strength = min(1.0, sum(strengths) / len(strengths) * abs(mtf_bias))
            blocks["multitimeframe"] = _Block(mtf_bias, mtf_strength, "; ".join(notes))
            trend_block = blocks.get("trend")
            trend_bias = trend_block.bias if trend_block is not None else 0.0
            if abs(mtf_bias) >= 0.5 and trend_bias != 0.0:
                if (mtf_bias > 0) != (trend_bias > 0):
                    silence.append(
                        "конфликт таймфреймов: старшие ТФ смотрят против базового"
                    )
        else:
            blocks["multitimeframe"] = _Block(0.0, 0.0, "нет старших таймфреймов")

        # -- качество данных ------------------------------------------------------
        reference = time.time() if now is None else float(now)
        quality = self._quality(
            base, data_age=reference - (int(base[-1]["time"]) + cfg.base_tf - cfg.utc_offset)
        )
        blocks["quality"] = quality

        details["silence"] = silence
        return blocks, details

    def _quality(self, base: Sequence[dict], data_age: float) -> "_Block":
        """Оценка качества данных: полнота баров и «свежесть»."""
        cfg = self.cfg
        bars = len(base)
        fullness = min(1.0, bars / max(1, cfg.min_bars * 2))
        limit = cfg.age_limit()
        freshness = 1.0 if limit <= 0 else max(0.0, min(1.0, 1.0 - (data_age / limit) * 0.5))
        # разрывы: если между соседними барами больше 2.5 ТФ - это пропуск
        gaps = 0
        times = [int(c["time"]) for c in base[-100:]]
        for i in range(1, len(times)):
            if times[i] - times[i - 1] > cfg.base_tf * 2.5:
                gaps += 1
        gap_penalty = min(1.0, gaps / 10.0)
        strength = max(0.0, min(1.0, 0.5 * fullness + 0.5 * freshness - 0.3 * gap_penalty))
        note = f"баров {bars}, возраст данных {int(data_age)} сек, пропусков {gaps}"
        return _Block(0.0, strength, note)


@dataclass
class _Block:
    """Оценка одного блока: направление (-1..1), сила (0..1), пояснение."""

    bias: float
    strength: float
    note: str

    @property
    def score(self) -> float:
        return 100.0 * abs(self.bias) * self.strength
