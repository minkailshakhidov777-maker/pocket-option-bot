"""Выплаты (payout) и расчёт прибыльности.

На тарифе Free payout недоступен (null) - тогда прибыльность не считается
и бот честно пишет об этом. На Lite payout приходит по инструментам.
"""

from __future__ import annotations

from typing import Any, Sequence

NO_PAYOUT_TEXT = "выплаты недоступны на этом тарифе - прибыльность не рассчитана"


def breakeven_winrate(payout: float | None) -> float | None:
    """Безубыточная доля выигрышей: 100 / (100 + payout).

    Единица ставки = 100 (условных единиц): успех = +payout, неудача = -100.
    """
    if payout is None:
        return None
    try:
        payout = float(payout)
    except (TypeError, ValueError):
        return None
    if payout <= 0:
        return None
    return 100.0 / (100.0 + payout)


def pnl_units(result: str, payout: float | None) -> float | None:
    """Прибыль в единицах payout: успех = +payout, неудача = -100."""
    if payout is None:
        return None
    try:
        payout = float(payout)
    except (TypeError, ValueError):
        return None
    return payout if result == "UP" else -100.0


def profitability(
    wins: int, losses: int, payout: float | None
) -> dict[str, Any]:
    """Итог по прибыльности для выборки сигналов."""
    total = wins + losses
    breakeven = breakeven_winrate(payout)
    if payout is None:
        return {
            "payout": None,
            "samples": total,
            "breakeven_winrate": None,
            "winrate": (wins / total) if total else None,
            "profit_units": None,
            "note": NO_PAYOUT_TEXT,
        }
    profit = wins * float(payout) - losses * 100.0
    return {
        "payout": float(payout),
        "samples": total,
        "breakeven_winrate": breakeven,
        "winrate": (wins / total) if total else None,
        "profit_units": profit,
        "note": (
            f"payout={float(payout):.0f}%, безубыточная доля выигрышей "
            f"{breakeven * 100:.1f}%"
        ),
    }


def summarize_with_payout(trades: Sequence[dict], payout: float | None) -> dict[str, Any]:
    """Прибыльность по списку сделок (dict-ы с полями result и опционально payout)."""
    wins = sum(1 for t in trades if t.get("result") == "UP")
    losses = sum(1 for t in trades if t.get("result") == "DOWN")
    used_payout = payout
    if used_payout is None:
        for trade in trades:
            if trade.get("payout") is not None:
                used_payout = trade["payout"]
                break
    return profitability(wins, losses, used_payout)
