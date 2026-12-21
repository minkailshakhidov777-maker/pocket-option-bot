"""Уровни поддержки/сопротивления: фракталы, кластеризация, «круглые» числа.

Все расчёты идут по закрытым барам (OHLC). Никаких внешних зависимостей.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Sequence


@dataclass(frozen=True)
class SwingPoint:
    """Фрактальный экстремум (swing high / swing low)."""

    index: int
    price: float
    kind: str  # "high" | "low"


@dataclass(frozen=True)
class Level:
    """Уровень поддержки или сопротивления."""

    price: float
    kind: str  # "support" | "resistance"
    touches: int
    strength: float  # 0..1
    source: str  # "swing" | "round"

    def as_dict(self) -> dict[str, Any]:
        return {
            "price": self.price,
            "kind": self.kind,
            "touches": self.touches,
            "strength": self.strength,
            "source": self.source,
        }


def _ohlc(candles: Sequence[dict]) -> tuple[list[float], list[float], list[float]]:
    highs = [float(c["high"]) for c in candles]
    lows = [float(c["low"]) for c in candles]
    closes = [float(c["close"]) for c in candles]
    return highs, lows, closes


def swing_points(
    highs: Sequence[float],
    lows: Sequence[float],
    left: int = 2,
    right: int = 2,
) -> list[SwingPoint]:
    """Фракталы: бар выше/ниже ``left`` соседей слева и ``right`` справа.

    Для подтверждённого бара нужен ``right`` баров справа - поэтому точка
    подтверждается с задержкой (это осознанно: сигнал появляется позже).
    """
    if left < 0 or right < 0:
        raise ValueError("left and right must be non-negative")
    hi = [float(v) for v in highs]
    lo = [float(v) for v in lows]
    out: list[SwingPoint] = []
    n = len(hi)
    for i in range(left, n - right):
        window_h = hi[i - left : i + right + 1]
        window_l = lo[i - left : i + right + 1]
        if hi[i] == max(window_h) and window_h.count(hi[i]) == 1:
            out.append(SwingPoint(index=i, price=hi[i], kind="high"))
        if lo[i] == min(window_l) and window_l.count(lo[i]) == 1:
            out.append(SwingPoint(index=i, price=lo[i], kind="low"))
    return out


def round_step(price: float) -> float:
    """Шаг «круглых» уровней, подобранный под цену инструмента."""
    p = abs(price)
    if p == 0:
        return 0.01
    if p >= 100:
        return 1.0
    if p >= 10:
        return 0.05
    if p >= 1:
        return 0.005
    if p >= 0.1:
        return 0.0005
    return 0.00005


def round_levels(price: float, count: int = 4) -> list[float]:
    """Ближайшие круглые уровни выше и ниже цены."""
    step = round_step(price)
    base = round(price / step) * step
    levels: list[float] = []
    for k in range(0, count + 1):
        levels.append(base + k * step)
        if k > 0:
            levels.append(base - k * step)
    return sorted(set(round(l, 10) for l in levels))


def count_touches(candles: Sequence[dict], level: float, tolerance: float) -> int:
    """Сколько раз цена касалась уровня (в пределах tolerance)."""
    touches = 0
    for c in candles:
        if abs(float(c["high"]) - level) <= tolerance or abs(float(c["low"]) - level) <= tolerance:
            touches += 1
    return touches


def build_levels(
    candles: Sequence[dict],
    atr_value: float | None = None,
    left: int = 2,
    right: int = 2,
    lookback: int = 300,
    round_count: int = 3,
    include_round: bool = True,
) -> list[Level]:
    """Собрать уровни поддержки/сопротивления по последним барам.

    Кластеры строятся по фрактальным экстремумам (окно left/right),
    дополняются «круглыми» числами. Касания считаются по всем барам выборки.
    """
    bars = list(candles)[-lookback:]
    if len(bars) < left + right + 1:
        return []
    highs, lows, closes = _ohlc(bars)
    price = closes[-1]
    if atr_value is not None and atr_value > 0:
        tolerance = max(atr_value * 0.3, price * 0.0002)
    else:
        tolerance = max(price * 0.0005, 1e-8)
    points = swing_points(highs, lows, left=left, right=right)
    clusters: list[dict[str, Any]] = []
    for point in sorted(points, key=lambda p: p.price):
        if clusters and abs(point.price - clusters[-1]["price_sum"] / clusters[-1]["count"]) <= tolerance:
            clusters[-1]["price_sum"] += point.price
            clusters[-1]["count"] += 1
            clusters[-1]["points"].append(point)
        else:
            clusters.append(
                {"price_sum": point.price, "count": 1, "points": [point]}
            )
    levels: list[Level] = []
    for cluster in clusters:
        level_price = cluster["price_sum"] / cluster["count"]
        touches = count_touches(bars, level_price, tolerance)
        strength = min(1.0, (touches + cluster["count"]) / 6.0)
        kind = "support" if level_price < price else "resistance"
        levels.append(
            Level(
                price=level_price,
                kind=kind,
                touches=touches,
                strength=strength,
                source="swing",
            )
        )
    if include_round:
        for level_price in round_levels(price, count=round_count):
            if any(abs(level_price - lv.price) <= tolerance for lv in levels):
                continue
            touches = count_touches(bars, level_price, tolerance)
            kind = "support" if level_price < price else "resistance"
            levels.append(
                Level(
                    price=level_price,
                    kind=kind,
                    touches=touches,
                    strength=min(1.0, touches / 4.0),
                    source="round",
                )
            )
    levels.sort(key=lambda lv: abs(lv.price - price))
    return levels


def nearest_level(
    levels: Iterable[Level], price: float, kind: str | None = None
) -> Level | None:
    """Ближайший уровень (по желанию - только поддержка или только сопротивление)."""
    candidates = [lv for lv in levels if kind is None or lv.kind == kind]
    if not candidates:
        return None
    return min(candidates, key=lambda lv: abs(lv.price - price))


def distance_in_atr(price: float, level: float, atr_value: float | None) -> float | None:
    """Расстояние до уровня в ATR (None, если ATR неизвестен)."""
    if not atr_value or atr_value <= 0:
        return None
    return abs(price - level) / atr_value


def levels_as_dicts(levels: Iterable[Level]) -> list[dict[str, Any]]:
    return [lv.as_dict() for lv in levels]
