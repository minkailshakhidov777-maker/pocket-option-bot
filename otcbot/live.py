"""Выбор режима работы (Free / Lite) по ответу /v1/usage.

Переключение должно быть одной переменной: ``LIVE_MODE=auto|free|lite`` и
``MODE=poll|sse``. При ``auto`` бот смотрит план в ответе /v1/usage и сам
выбирает SSE (Lite) либо REST-поллинг (Free).
"""

from __future__ import annotations

from typing import Any

MODE_POLL = "poll"
MODE_SSE = "sse"

PLAN_LITE = "lite"
PLAN_FREE = "free"


def detect_plan(payload: Any) -> str | None:
    """Определить план (free/lite) по ответу /v1/usage. None - неизвестно."""
    if not isinstance(payload, dict):
        return None
    data: dict[str, Any] = payload
    for key in ("data", "usage", "plan", "account"):
        nested = data.get(key)
        if isinstance(nested, dict):
            data = {**payload, **nested}
            break
    for name in ("plan", "plan_name", "tier", "subscription", "level"):
        value = data.get(name)
        if isinstance(value, dict):
            value = value.get("name") or value.get("id")
        if isinstance(value, str):
            low = value.lower()
            if "lite" in low or "pro" in low or "premium" in low:
                return PLAN_LITE
            if "free" in low or "basic" in low:
                return PLAN_FREE
    # fallback: по квоте (Lite - 7000/день)
    for key in ("limit", "daily_limit", "requests_limit", "quota"):
        value = data.get(key)
        if isinstance(value, (int, float)) and value >= 1000:
            return PLAN_LITE
    return None


def stream_available(payload: Any) -> bool:
    """Есть ли в ответе /v1/usage признак доступности SSE-потока."""
    if not isinstance(payload, dict):
        return False
    text = str(payload).lower()
    if "stream" in text or "sse" in text:
        return True
    return False


def choose_mode(live_mode: str, usage: Any = None) -> str:
    """Выбрать режим опроса.

    live_mode:
      * ``free`` - всегда REST-поллинг;
      * ``lite`` - всегда SSE (если план не позволяет - честно откатимся на poll);
      * ``auto`` - по ответу /v1/usage: Lite -> sse, Free -> poll.
    """
    live = (live_mode or "auto").strip().lower()
    plan = detect_plan(usage)
    if live == "free":
        return MODE_POLL
    if live == "lite":
        # План неизвестен (usage недоступен) - SSE не включаем: это платная опция.
        return MODE_SSE if plan == PLAN_LITE else MODE_POLL
    # auto
    if plan == PLAN_LITE:
        return MODE_SSE
    return MODE_POLL


def describe_mode(mode: str, live_mode: str, usage: Any = None) -> str:
    """Человекочитаемое описание выбранного режима (для логов и /status)."""
    plan = detect_plan(usage)
    plan_txt = plan or "неизвестен"
    if mode == MODE_SSE:
        return (
            f"режим SSE (живой поток), LIVE_MODE={live_mode}, план: {plan_txt}. "
            "Сигнал считается сразу после закрытия бара."
        )
    return (
        f"режим REST-поллинг, LIVE_MODE={live_mode}, план: {plan_txt}. "
        "Данные приходят с задержкой, сигнал - анализ закрытого бара."
    )
