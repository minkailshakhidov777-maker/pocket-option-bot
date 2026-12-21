"""Технические индикаторы (чистый Python, без numpy/pandas).

Все функции возвращают список той же длины, что и входные данные.
В позициях, где данных недостаточно, стоит ``None`` (никаких NaN).

Формулы
-------
* ``sma``    - простая скользящая средняя.
* ``ema``    - экспоненциальная средняя, старт = SMA первых ``period`` значений,
               далее ``ema = alpha * x + (1 - alpha) * ema_prev``, alpha = 2/(period+1).
* ``rsi``    - RSI Уайлдера: средние прирост/убыток сглаживаются как
               ``avg = (avg * (period - 1) + value) / period``; RSI = 100 - 100/(1+RS).
* ``macd``   - EMA(fast) - EMA(slow), сигнальная линия = EMA(macd, signal).
* ``bollinger`` - mid = SMA(period), std - генеральное среднеквадратическое отклонение,
               upper/lower = mid ± mult * std, width_pct = (upper - lower) / mid * 100.
* ``stochastic`` - %K = 100 * (close - min_low) / (max_high - min_low) за k баров,
               %D = SMA(%K, d).
* ``atr``    - True Range = max(high-low, |high-prev_close|, |low-prev_close|),
               сглаживание Уайлдера, как у RSI.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True)
class MACDPoint:
    """Значения MACD на одном баре."""

    macd: float
    signal: float
    hist: float


@dataclass(frozen=True)
class BBPoint:
    """Полосы Боллинджера на одном баре."""

    mid: float
    upper: float
    lower: float
    width_pct: float
    width_abs: float = 0.0


@dataclass(frozen=True)
class StochPoint:
    """Стохастик на одном баре."""

    k: float
    d: float


@dataclass(frozen=True)
class TrendPoint:
    """Результат линейной регрессии по закрытиям."""

    slope: float
    r2: float


def _clean(values: Sequence[float]) -> list[float]:
    return [float(v) for v in values]


def sma(values: Sequence[float], period: int) -> list[float | None]:
    """Простая скользящая средняя; первые period-1 значений - None."""
    data = _clean(values)
    out: list[float | None] = [None] * len(data)
    if period <= 0:
        raise ValueError("period must be positive")
    total = 0.0
    for i, value in enumerate(data):
        total += value
        if i >= period:
            total -= data[i - period]
        if i >= period - 1:
            out[i] = total / period
    return out


def ema(values: Sequence[float], period: int) -> list[float | None]:
    """Экспоненциальная средняя со стартом по SMA."""
    data = _clean(values)
    out: list[float | None] = [None] * len(data)
    if period <= 0:
        raise ValueError("period must be positive")
    if len(data) < period:
        return out
    alpha = 2.0 / (period + 1.0)
    prev = sum(data[:period]) / period
    out[period - 1] = prev
    for i in range(period, len(data)):
        prev = alpha * data[i] + (1.0 - alpha) * prev
        out[i] = prev
    return out


def rsi(closes: Sequence[float], period: int = 14) -> list[float | None]:
    """RSI Уайлдера."""
    data = _clean(closes)
    out: list[float | None] = [None] * len(data)
    if period <= 0:
        raise ValueError("period must be positive")
    if len(data) <= period:
        return out
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        change = data[i] - data[i - 1]
        if change >= 0:
            gains += change
        else:
            losses -= change
    avg_gain = gains / period
    avg_loss = losses / period
    out[period] = 100.0 if avg_loss == 0 else 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    for i in range(period + 1, len(data)):
        change = data[i] - data[i - 1]
        gain = change if change > 0 else 0.0
        loss = -change if change < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
        out[i] = 100.0 if avg_loss == 0 else 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    return out


def macd(
    closes: Sequence[float], fast: int = 12, slow: int = 26, signal: int = 9
) -> list[MACDPoint | None]:
    """MACD, сигнальная линия и гистограмма."""
    data = _clean(closes)
    out: list[MACDPoint | None] = [None] * len(data)
    fast_ema = ema(data, fast)
    slow_ema = ema(data, slow)
    macd_line: list[float | None] = []
    for f, s in zip(fast_ema, slow_ema):
        macd_line.append(None if f is None or s is None else f - s)
    first = next((i for i, v in enumerate(macd_line) if v is not None), None)
    if first is None:
        return out
    compact = [v for v in macd_line[first:] if v is not None]
    sig = ema(compact, signal)
    for idx, value in enumerate(macd_line):
        if value is None:
            continue
        sig_value = sig[idx - first]
        if sig_value is None:
            continue
        out[idx] = MACDPoint(macd=value, signal=sig_value, hist=value - sig_value)
    return out


def bollinger(
    closes: Sequence[float], period: int = 20, mult: float = 2.0
) -> list[BBPoint | None]:
    """Полосы Боллинджера."""
    data = _clean(closes)
    out: list[BBPoint | None] = [None] * len(data)
    if period <= 0:
        raise ValueError("period must be positive")
    for i in range(period - 1, len(data)):
        window = data[i - period + 1 : i + 1]
        mid = sum(window) / period
        var = sum((x - mid) ** 2 for x in window) / period
        std = var ** 0.5
        upper = mid + mult * std
        lower = mid - mult * std
        width_pct = 0.0 if mid == 0 else (upper - lower) / abs(mid) * 100.0
        out[i] = BBPoint(
            mid=mid,
            upper=upper,
            lower=lower,
            width_pct=width_pct,
            width_abs=upper - lower,
        )
    return out


def stochastic(
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    k: int = 14,
    d: int = 3,
) -> list[StochPoint | None]:
    """Стохастик: %K и его SMA(%D)."""
    hi = _clean(highs)
    lo = _clean(lows)
    cl = _clean(closes)
    if not (len(hi) == len(lo) == len(cl)):
        raise ValueError("highs, lows and closes must have equal length")
    out: list[StochPoint | None] = [None] * len(cl)
    if k <= 0 or d <= 0:
        raise ValueError("k and d must be positive")
    k_line: list[float | None] = [None] * len(cl)
    for i in range(k - 1, len(cl)):
        hh = max(hi[i - k + 1 : i + 1])
        ll = min(lo[i - k + 1 : i + 1])
        k_line[i] = 50.0 if hh == ll else 100.0 * (cl[i] - ll) / (hh - ll)
    values = [v for v in k_line if v is not None]
    if not values:
        return out
    d_line = sma(values, d)
    offset = next(i for i, v in enumerate(k_line) if v is not None)
    for i in range(offset, len(cl)):
        if k_line[i] is None:
            continue
        dv = d_line[i - offset]
        if dv is None:
            continue
        out[i] = StochPoint(k=float(k_line[i]), d=float(dv))
    return out


def true_ranges(
    highs: Sequence[float], lows: Sequence[float], closes: Sequence[float]
) -> list[float | None]:
    """True Range по барам (первый бар без предыдущего закрытия - None)."""
    hi = _clean(highs)
    lo = _clean(lows)
    cl = _clean(closes)
    if not (len(hi) == len(lo) == len(cl)):
        raise ValueError("highs, lows and closes must have equal length")
    out: list[float | None] = [None] * len(cl)
    for i in range(1, len(cl)):
        out[i] = max(
            hi[i] - lo[i],
            abs(hi[i] - cl[i - 1]),
            abs(lo[i] - cl[i - 1]),
        )
    return out


def atr(
    highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], period: int = 14
) -> list[float | None]:
    """ATR Уайлдера."""
    data = _clean(closes)
    out: list[float | None] = [None] * len(data)
    if period <= 0:
        raise ValueError("period must be positive")
    tr = true_ranges(highs, lows, closes)
    tr_values = [v for v in tr if v is not None]
    if len(tr_values) < period:
        return out
    offset = next(i for i, v in enumerate(tr) if v is not None)
    prev = sum(tr_values[:period]) / period
    out[offset + period - 1] = prev
    for i in range(offset + period, len(data)):
        value = tr[i]
        if value is None:
            continue
        prev = (prev * (period - 1) + value) / period
        out[i] = prev
    return out


def linreg(values: Sequence[float]) -> TrendPoint | None:
    """Линейная регрессия по значениям: наклон и коэффициент детерминации."""
    data = _clean(values)
    n = len(data)
    if n < 3:
        return None
    xs = list(range(n))
    mean_x = sum(xs) / n
    mean_y = sum(data) / n
    sxx = sum((x - mean_x) ** 2 for x in xs)
    if sxx == 0:
        return None
    sxy = sum((xs[i] - mean_x) * (data[i] - mean_y) for i in range(n))
    slope = sxy / sxx
    syy = sum((y - mean_y) ** 2 for y in data)
    r2 = 0.0 if syy == 0 else (sxy ** 2) / (sxx * syy)
    return TrendPoint(slope=slope, r2=r2)


def percentile_rank(values: Sequence[float], value: float) -> float | None:
    """Доля значений выборки, не превышающих value (0..1)."""
    data = [float(v) for v in values]
    if not data:
        return None
    below = sum(1 for v in data if v <= value)
    return below / len(data)


def median(values: Sequence[float]) -> float | None:
    data = sorted(float(v) for v in values)
    if not data:
        return None
    mid = len(data) // 2
    if len(data) % 2:
        return data[mid]
    return (data[mid - 1] + data[mid]) / 2.0
