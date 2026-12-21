"""Свечные паттерны.

Каждый паттерн возвращает ``(name, direction, strength)`` либо ``None``.
``direction``: "bullish" | "bearish" | "neutral".
``strength``: 0..1 - насколько сильно выражен паттерн на текущих барах.

Работают по закрытым барам (словари с ключами open/high/low/close).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

CANDLE_KEYS = ("open", "high", "low", "close")


@dataclass(frozen=True)
class Pattern:
    """Найденный паттерн на последнем баре."""

    name: str
    direction: str
    strength: float

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "direction": self.direction, "strength": self.strength}


def _body(c: dict) -> float:
    return abs(float(c["close"]) - float(c["open"]))


def _range(c: dict) -> float:
    return max(1e-12, float(c["high"]) - float(c["low"]))


def _bullish(c: dict) -> bool:
    return float(c["close"]) >= float(c["open"])


def _upper_shadow(c: dict) -> float:
    return float(c["high"]) - max(float(c["open"]), float(c["close"]))


def _lower_shadow(c: dict) -> float:
    return min(float(c["open"]), float(c["close"])) - float(c["low"])


def _trend_up(closes: Sequence[float], lookback: int = 5) -> bool:
    if len(closes) < lookback + 1:
        return False
    return closes[-1] > closes[-lookback - 1]


def _trend_down(closes: Sequence[float], lookback: int = 5) -> bool:
    if len(closes) < lookback + 1:
        return False
    return closes[-1] < closes[-lookback - 1]


def doji(candles: Sequence[dict]) -> Pattern | None:
    """Доджи: тело почти отсутствует."""
    if len(candles) < 1:
        return None
    c = candles[-1]
    ratio = _body(c) / _range(c)
    if ratio <= 0.1:
        return Pattern("doji", "neutral", min(1.0, (0.1 - ratio) / 0.1) * 0.5 + 0.2)
    return None


def hammer(candles: Sequence[dict]) -> Pattern | None:
    """Молот: длинная нижняя тень, короткое тело вверху диапазона."""
    if len(candles) < 2:
        return None
    c = candles[-1]
    body = _body(c)
    rng = _range(c)
    lower = _lower_shadow(c)
    upper = _upper_shadow(c)
    if body <= 0 or lower < 2 * body or upper > body:
        return None
    if (float(c["close"]) - float(c["low"])) / rng < 0.6:
        return None
    strength = min(1.0, lower / (body + 1e-12) / 4.0)
    return Pattern("hammer", "bullish", 0.4 + 0.4 * strength)


def inverted_hammer(candles: Sequence[dict]) -> Pattern | None:
    """Перевёрнутый молот: длинная верхняя тень, тело внизу диапазона."""
    if len(candles) < 2:
        return None
    c = candles[-1]
    body = _body(c)
    rng = _range(c)
    upper = _upper_shadow(c)
    lower = _lower_shadow(c)
    if body <= 0 or upper < 2 * body or lower > body:
        return None
    if (float(c["high"]) - float(c["close"])) / rng < 0.6:
        return None
    strength = min(1.0, upper / (body + 1e-12) / 4.0)
    return Pattern("inverted_hammer", "bullish", 0.35 + 0.4 * strength)


def shooting_star(candles: Sequence[dict]) -> Pattern | None:
    """Падающая звезда: длинная верхняя тень после роста."""
    if len(candles) < 6:
        return None
    c = candles[-1]
    closes = [float(x["close"]) for x in candles]
    if not _trend_up(closes[:-1], 5):
        return None
    body = _body(c)
    rng = _range(c)
    upper = _upper_shadow(c)
    lower = _lower_shadow(c)
    if body <= 0 or upper < 2 * body or lower > body:
        return None
    if (float(c["high"]) - float(c["close"])) / rng < 0.6:
        return None
    strength = min(1.0, upper / (body + 1e-12) / 4.0)
    return Pattern("shooting_star", "bearish", 0.4 + 0.4 * strength)


def engulfing(candles: Sequence[dict]) -> Pattern | None:
    """Бычье/медвежье поглощение."""
    if len(candles) < 2:
        return None
    prev, cur = candles[-2], candles[-1]
    if _bullish(prev) == _bullish(cur):
        return None
    if _body(cur) <= _body(prev):
        return None
    if _bullish(cur):
        if not (float(cur["close"]) >= float(prev["open"]) and float(cur["open"]) <= float(prev["close"])):
            return None
    else:
        if not (float(cur["close"]) <= float(prev["open"]) and float(cur["open"]) >= float(prev["close"])):
            return None
    strength = min(1.0, _body(cur) / max(_body(prev), 1e-12) / 2.0)
    name = "bullish_engulfing" if _bullish(cur) else "bearish_engulfing"
    return Pattern(name, "bullish" if _bullish(cur) else "bearish", 0.4 + 0.4 * strength)


def star_pattern(candles: Sequence[dict]) -> Pattern | None:
    """Утренняя/вечерняя звезда."""
    if len(candles) < 3:
        return None
    a, b, c = candles[-3], candles[-2], candles[-1]
    body_a, body_b, body_c = _body(a), _body(b), _body(c)
    if body_b <= 0 or body_b > 0.5 * min(body_a, body_c):
        return None
    if body_c <= body_a:
        return None
    if _bullish(a) or not _bullish(c):
        return None
    strength = min(1.0, (body_a + body_c) / max(body_a + body_c, 1e-12))
    return Pattern("morning_star", "bullish", 0.5 + 0.3 * strength)


def three_soldiers(candles: Sequence[dict]) -> Pattern | None:
    """Три белых солдата."""
    if len(candles) < 3:
        return None
    a, b, c = candles[-3], candles[-2], candles[-1]
    if not (_bullish(a) and _bullish(b) and _bullish(c)):
        return None
    if not (float(b["close"]) > float(a["close"]) and float(c["close"]) > float(b["close"])):
        return None
    if _upper_shadow(c) > _body(c) * 0.5:
        return None
    return Pattern("three_white_soldiers", "bullish", 0.6)


def three_crows(candles: Sequence[dict]) -> Pattern | None:
    """Три чёрных вороны."""
    if len(candles) < 3:
        return None
    a, b, c = candles[-3], candles[-2], candles[-1]
    if _bullish(a) or _bullish(b) or _bullish(c):
        return None
    if not (float(b["close"]) < float(a["close"]) and float(c["close"]) < float(b["close"])):
        return None
    if _lower_shadow(c) > _body(c) * 0.5:
        return None
    return Pattern("three_black_crows", "bearish", 0.6)


def harami(candles: Sequence[dict]) -> Pattern | None:
    """Харами: маленькое тело внутри большого предыдущего тела."""
    if len(candles) < 2:
        return None
    prev, cur = candles[-2], candles[-1]
    if _body(cur) >= _body(prev):
        return None
    if not (
        float(cur["high"]) <= float(prev["high"]) and float(cur["low"]) >= float(prev["low"])
    ):
        return None
    direction = "bearish" if _bullish(prev) else "bullish"
    strength = min(1.0, 1.0 - _body(cur) / max(_body(prev), 1e-12))
    return Pattern("harami", direction, 0.3 + 0.3 * strength)


def pin_bar(candles: Sequence[dict]) -> Pattern | None:
    """Бычий/медвежий пин-бар: длинная тень при маленьком теле."""
    if len(candles) < 3:
        return None
    c = candles[-1]
    closes = [float(x["close"]) for x in candles]
    body = _body(c)
    rng = _range(c)
    lower = _lower_shadow(c)
    upper = _upper_shadow(c)
    if body > 0.35 * rng:
        return None
    if lower >= 2 * body and lower > upper and _trend_down(closes[:-1], 3):
        strength = min(1.0, lower / (body + 1e-12) / 4.0)
        return Pattern("bullish_pin_bar", "bullish", 0.4 + 0.4 * strength)
    if upper >= 2 * body and upper > lower and _trend_up(closes[:-1], 3):
        strength = min(1.0, upper / (body + 1e-12) / 4.0)
        return Pattern("bearish_pin_bar", "bearish", 0.4 + 0.4 * strength)
    return None


DETECTORS = (
    doji,
    hammer,
    inverted_hammer,
    shooting_star,
    engulfing,
    star_pattern,
    three_soldiers,
    three_crows,
    harami,
    pin_bar,
)


def detect_patterns(candles: Sequence[dict]) -> list[Pattern]:
    """Все паттерны, найденные на последнем баре."""
    if len(candles) < 2:
        return []
    found: list[Pattern] = []
    for detector in DETECTORS:
        try:
            pattern = detector(candles)
        except (IndexError, KeyError, TypeError, ZeroDivisionError):
            pattern = None
        if pattern is not None:
            found.append(pattern)
    return found


def dominant_direction(patterns: Sequence[Pattern]) -> tuple[str, float]:
    """Направление, суммированное по найденным паттернам, и сила (0..1)."""
    bull = sum(p.strength for p in patterns if p.direction == "bullish")
    bear = sum(p.strength for p in patterns if p.direction == "bearish")
    if bull == 0 and bear == 0:
        return "neutral", 0.0
    if bull >= bear:
        total = bull + bear
        return "bullish", min(1.0, bull / total) if total else 0.0
    total = bull + bear
    return "bearish", min(1.0, bear / total) if total else 0.0
