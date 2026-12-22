"""Слой интерфейса Telegram: состояние, кнопки, тексты, разбор callback-ов.

Всё, что бот показывает пользователю, собирается здесь - так тексты
легко покрыть тестами, а состояние (пара, таймфрейм, режим) лежит в
SQLite (таблица ``meta``) и переживает перезапуск на Railway.

Принципы:
    * ``score`` - технический балл соответствия, НЕ вероятность выигрыша;
    * проценты показываются только там, где есть данные;
    * если payout недоступен (тариф Free) - так и пишем, ничего не придумываем.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence
from zoneinfo import ZoneInfo

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .candles import TF_LABELS, tf_label
from .config import PROVIDER_OTCFEED, Config
from .payout import NO_PAYOUT_TEXT

MSK = ZoneInfo("Europe/Moscow")
UTC = timezone.utc

CALLBACK_PREFIX = "ui:"

#: Таймфреймы, доступные в интерфейсе (секунды).
UI_TIMEFRAMES: tuple[int, ...] = (60, 120, 180, 300, 900)

#: Текст про то, что score - не вероятность.
SCORE_DISCLAIMER = "Технический балл соответствия, НЕ вероятность выигрыша"

#: Честный текст про отсутствие payout.
PAYOUT_UNAVAILABLE = NO_PAYOUT_TEXT


# ---------------------------------------------------------------------------
# состояние (в SQLite, таблица meta)
# ---------------------------------------------------------------------------
@dataclass
class UserState:
    """Настройки пользователя, сохранённые в базе."""

    pair: str = "EURUSD_otc"
    timeframe: int = 300
    live_mode: str = "auto"
    auto_broadcast: bool = True
    analysis_running: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "pair": self.pair,
            "timeframe": int(self.timeframe),
            "live_mode": self.live_mode,
            "auto_broadcast": bool(self.auto_broadcast),
            "analysis_running": bool(self.analysis_running),
        }

    @classmethod
    def from_dict(cls, data: Any, defaults: "UserState | None" = None) -> "UserState":
        base = defaults or cls()
        if not isinstance(data, dict):
            return base
        pair = data.get("pair")
        tf = data.get("timeframe")
        mode = str(data.get("live_mode") or base.live_mode).lower()
        if mode not in ("auto", "free", "lite"):
            mode = base.live_mode
        try:
            tf_int = int(tf)
        except (TypeError, ValueError):
            tf_int = base.timeframe
        if tf_int not in UI_TIMEFRAMES:
            tf_int = base.timeframe
        return cls(
            pair=str(pair) if pair else base.pair,
            timeframe=tf_int,
            live_mode=mode,
            auto_broadcast=bool(data.get("auto_broadcast", base.auto_broadcast)),
            analysis_running=bool(data.get("analysis_running", base.analysis_running)),
        )


STATE_KEY = "ui_state"


def default_state(cfg: Config | None = None) -> UserState:
    """Состояние по умолчанию (пара и ТФ берутся из конфигурации)."""
    if cfg is None:
        return UserState()
    pair = cfg.symbols[0] if cfg.symbols else "EURUSD_otc"
    tf = cfg.signal_base_tf if cfg.signal_base_tf in UI_TIMEFRAMES else 300
    return UserState(pair=pair, timeframe=tf, live_mode=cfg.live_mode or "auto")


async def load_state(storage, cfg: Config | None = None) -> UserState:
    """Прочитать состояние из базы (с запасными значениями)."""
    defaults = default_state(cfg)
    raw = await storage.get_meta(STATE_KEY)
    if not raw:
        return defaults
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return defaults
    return UserState.from_dict(data, defaults)


async def save_state(storage, state: UserState) -> None:
    """Сохранить состояние в базу."""
    await storage.set_meta(STATE_KEY, json.dumps(state.as_dict(), ensure_ascii=False))


# ---------------------------------------------------------------------------
# callback-данные
# ---------------------------------------------------------------------------
@dataclass
class Callback:
    """Разобранные callback-данные кнопки."""

    action: str
    arg: str = ""

    @property
    def data(self) -> str:
        return make_callback(self.action, self.arg)


def make_callback(action: str, arg: str = "") -> str:
    """Собрать строку callback-данных."""
    return f"{CALLBACK_PREFIX}{action}" + (f":{arg}" if arg else "")


def parse_callback(raw: str | None) -> Callback | None:
    """Разобрать callback-данные. None - если это не наши кнопки."""
    if not raw or not isinstance(raw, str):
        return None
    if not raw.startswith(CALLBACK_PREFIX):
        return None
    body = raw[len(CALLBACK_PREFIX):]
    if not body:
        return None
    action, _, arg = body.partition(":")
    action = action.strip()
    if not action:
        return None
    return Callback(action=action, arg=arg.strip())


# ---------------------------------------------------------------------------
# форматирование
# ---------------------------------------------------------------------------
def fmt_ts(ts: int | float | None, utc_offset: int = 7200) -> str:
    """Время по Москве из таймстемпа брокера (часы брокера = UTC+2)."""
    if ts is None:
        return "—"
    try:
        value = float(ts)
    except (TypeError, ValueError):
        return "—"
    moment = datetime.fromtimestamp(value - utc_offset, tz=UTC).astimezone(MSK)
    return moment.strftime("%d.%m.%Y %H:%M")


def fmt_age(seconds: float | None) -> str:
    """Возраст данных человеческим языком."""
    if seconds is None:
        return "—"
    sec = int(seconds)
    if sec < 60:
        return f"{sec} с"
    if sec < 3600:
        return f"{sec // 60} мин {sec % 60} с"
    if sec < 86400:
        return f"{sec // 3600} ч {sec % 3600 // 60} мин"
    return f"{sec // 86400} дн"


def tf_options() -> list[tuple[int, str]]:
    """Список (секунды, подпись) для кнопок выбора таймфрейма."""
    return [(tf, tf_label(tf)) for tf in UI_TIMEFRAMES]


def human_direction(direction: str) -> str:
    return "BUY" if str(direction).upper() == "BUY" else "SELL"


def direction_emoji(direction: str) -> str:
    return "🟢" if str(direction).upper() == "BUY" else "🔴"


def _bullet_list(items: Iterable[str], limit: int = 8) -> list[str]:
    out: list[str] = []
    for item in items:
        text = str(item).strip()
        if text:
            out.append(f"• {text}")
        if len(out) >= limit:
            break
    return out


def _clip(text: str, limit: int = 3800) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3].rstrip() + "..."


# ---------------------------------------------------------------------------
# тексты
# ---------------------------------------------------------------------------
def render_start(state: UserState, cfg: Config | None = None, suspended: bool = False) -> str:
    """Стартовое сообщение: что умеет бот и как пользоваться."""
    mode_txt = describe_mode_text(cfg.mode if cfg else "poll", state.live_mode)
    banner = (
        "\n⚠️ <b>Внимание: доступ к котировкам закрыт тарифом.</b>\n"
        "Провайдер отвечает «тариф не даёт доступ к API» (HTTP 402), "
        "поэтому свежих данных сейчас нет и сигналы посчитать не по чему. "
        "Нужен тариф Lite ($15/мес) либо возврат бесплатного тарифа.\n"
        if suspended
        else ""
    )
    provider_note = ""
    if cfg is not None and getattr(cfg, "provider", "") == PROVIDER_OTCFEED:
        delay_min = int(getattr(cfg, "data_delay_min", 15))
        provider_note = (
            f"<b>Источник котировок:</b> OTCFeed (книга {getattr(cfg, 'broker', 'pocketoption')}), "
            f"данные с задержкой {delay_min} мин - это НЕ котировки реального времени.\n"
        )
    else:
        provider_note = "<b>Источник котировок:</b> OTCharts\n"
    return _clip(
        "🤖 <b>Pocket Option OTC — бот аналитики</b>\n"
        "\n"
        "Бот смотрит котировки OTC-инструментов и ищет моменты, где "
        "технические индикаторы сходятся. Когда сигнал есть - показывает, почему.\n"
        + provider_note
        + "\n"
        "<b>Как пользоваться</b>\n"
        "1) Нажмите «📊 Выбрать пару» - выберите инструмент.\n"
        "2) Нажмите «⏱ Выбрать таймфрейм» - M1, M2, M3, M5 или M15.\n"
        "3) Нажмите «🟢 Получить BUY» или «🔴 Получить SELL» - бот посчитает "
        "сигнал по выбранной паре и ТФ.\n"
        "4) «📋 История сигналов» - что было раньше, «📈 Статистика» - общая картина.\n"
        "\n"
        f"<b>Сейчас выбрано:</b> {state.pair}, {tf_label(state.timeframe)}\n"
        f"<b>Режим работы:</b> {mode_txt}\n"
        + banner
        + "\n"
        "<b>Что бот НЕ делает</b>\n"
        "• не торгует и не открывает сделки за вас;\n"
        "• не гарантирует прибыль - score это технический балл, а не вероятность;\n"
        "• не использует ваши деньги и не требует карты.\n"
        "\n"
        "<b>Тарифы</b>\n"
        "• Free: 200 запросов, обновление данных примерно раз в 4,5 часа, "
        "живого потока и выплат нет - автоматической рассылки не будет.\n"
        "• Lite ($15/мес, покупается вами): живой поток, авто-рассылка сигналов "
        "и выплаты. Переключение - кнопка «⚙️ Настройки» → «💳 Тарифы».\n"
        "\n"
        "Команды: /status, /price, /candles M1 10, /signals, /stats, /analyze, /help"
    )


def describe_mode_text(mode: str, live_mode: str = "auto") -> str:
    """Человекочитаемое описание режима работы."""
    if mode == "sse":
        return "живой поток (SSE) - сигналы приходят сразу после закрытия бара"
    return (
        "REST-опрос - данные обновляются примерно раз в 4,5 часа, "
        "поэтому автоматической рассылки нет"
    )


def render_help() -> str:
    """Справка /help."""
    return _clip(
        "<b>Справка по боту</b>\n"
        "\n"
        "<b>Кнопки</b>\n"
        "🚀 Начать анализ - включить/выключить автоматический анализ и показать статус.\n"
        "📊 Выбрать пару - список OTC-инструментов (выбор сохраняется).\n"
        "⏱ Выбрать таймфрейм - M1, M2, M3, M5, M15 (выбор сохраняется).\n"
        "🟢 Получить BUY - разовый сигнал вверх по выбранной паре и ТФ.\n"
        "🔴 Получить SELL - разовый сигнал вниз.\n"
        "📋 История сигналов - последние сигналы с исходами.\n"
        "📈 Статистика - winrate, разбивка по парам и ТФ, средний балл.\n"
        "⚙️ Настройки - режим данных, рассылка, проверка ключа, тарифы.\n"
        "\n"
        "<b>Команды</b>\n"
        "/status - состояние сбора данных\n"
        "/price - последняя котировка\n"
        "/candles M1 10 - последние свечи\n"
        "/signals - история сигналов\n"
        "/stats - статистика\n"
        "/analyze - текущий вердикт по сигнальному ядру\n"
        "/help - эта справка\n"
        "\n"
        "<b>Тарифы</b>\n"
        "• Free (текущий): 200 запросов на первый месяц, обновление данных раз в ~4,5 часа, "
        "живого потока и выплат нет.\n"
        "• Lite ($15/мес, покупается вами): живой поток, авто-рассылка сигналов, "
        "выплаты и расчёт прибыльности.\n"
        "\n"
        "<b>Честно</b>\n"
        "Бот не торгует и не гарантирует прибыль. Score - технический балл "
        "соответствия индикаторов, а не вероятность выигрыша."
    )


def render_status_card(
    state: UserState,
    cfg: Config,
    mode: str | None = None,
    plan: str | None = None,
    last_poll_ts: float | None = None,
    next_poll_min: int | None = None,
    suspended: bool = False,
) -> str:
    """Карточка статуса (кнопка «Начать анализ» и раздел «статус»)."""
    mode = mode or cfg.mode
    lines = [
        "🚀 <b>Автоматический анализ</b>",
        f"Состояние: {'включён' if state.analysis_running else 'выключен'}",
        f"Рассылка сигналов: {'включена' if state.auto_broadcast else 'выключена'}",
        "",
        f"Пара: {state.pair}",
        f"Таймфрейм: {tf_label(state.timeframe)}",
        f"Режим данных: {describe_mode_text(mode, state.live_mode)}",
    ]
    if plan:
        lines.append(f"Тариф: {plan}")
    if getattr(cfg, "provider", "") == PROVIDER_OTCFEED:
        delay_min = int(getattr(cfg, "data_delay_min", 15))
        lines.append(f"Источник котировок: OTCFeed, задержка данных {delay_min} мин")
        lines.append(
            "Бесплатный тариф OTCFeed: живой поток недоступен, данные обновляются "
            f"раз в ~{max(1, int(getattr(cfg, 'poll_interval', 300) // 60))} мин и отстают "
            f"на {delay_min} мин."
        )
    if suspended:
        lines.append(
            "⚠️ Доступ к котировкам закрыт тарифом (HTTP 402): свежих данных "
            "нет, сигналы посчитать не по чему. Нужен Lite ($15/мес) или "
            "возврат бесплатного тарифа."
        )
    elif mode != "sse":
        lines.append(
            "На тарифе Free автоматическая рассылка недоступна: данные приходят "
            "раз в ~4,5 часа, живой поток - только на Lite."
        )
        if next_poll_min is not None:
            lines.append(f"Следующий опрос примерно через {next_poll_min} мин.")
        lines.append("Сигнал можно получить кнопкой 🟢/🔴 - это работает в любом режиме.")
    else:
        lines.append("В режиме Lite бот сам пришлёт сигнал, как только он появится.")
    if last_poll_ts:
        lines.append(f"Последнее обновление данных: {fmt_ts(last_poll_ts)}")
    return "\n".join(lines)


def render_signal(signal: Any, cfg: Config | None = None, utc_offset: int = 7200) -> str:
    """Текст сигнала: всё, что должен знать пользователь."""
    direction = human_direction(getattr(signal, "direction", ""))
    score = float(getattr(signal, "score", 0.0) or 0.0)
    strength = getattr(signal, "strength_label", "") or ""
    tf = int(getattr(signal, "timeframe", 0) or 0)
    expiry = int(getattr(signal, "expiry_ts", 0) or 0)
    entry = int(getattr(signal, "entry_ts", 0) or 0)
    base_tf = tf or 300
    bars = max(1, round((expiry - entry) / base_tf)) if expiry and entry else 1
    lines = [
        f"{direction_emoji(direction)} <b>{direction} · {getattr(signal, 'pair', '')}</b>",
        "",
        f"Вход: {fmt_ts(entry, utc_offset)}",
        f"Экспирация: {fmt_ts(expiry, utc_offset)} ({bars} бар(а) {tf_label(base_tf)})",
        f"Таймфрейм: {tf_label(base_tf)}",
    ]
    price = getattr(signal, "entry_price", None)
    if price is not None:
        lines.append(f"Цена входа: {float(price):.5f}")
    lines.append(f"Технический балл: {score:.1f}" + (f" ({strength})" if strength else ""))
    lines.append(f"⚠️ {SCORE_DISCLAIMER}")
    lines.append("")
    lines.append("<b>Почему такое направление:</b>")
    lines.extend(_bullet_list(getattr(signal, "reasons", []) or []) or ["—"])
    lines.append("")
    confirmations = getattr(signal, "confirmations", []) or []
    lines.append(f"<b>Подтверждения ({len(confirmations)}):</b>")
    lines.extend(_bullet_list(confirmations) or ["—"])
    lines.append("")
    age = getattr(signal, "data_age_sec", None)
    lines.append(f"Возраст данных: {fmt_age(age)}")
    latency = getattr(signal, "latency_ms", None)
    lines.append(
        "Задержка (закрытие бара → сигнал): "
        + (f"{float(latency):.0f} мс" if latency is not None else "—")
    )
    quote_age = getattr(signal, "quote_age_ms", None)
    if quote_age is not None:
        lines.append(f"Задержка котировки: {float(quote_age):.0f} мс")
    source = getattr(signal, "data_source", "poll") or "poll"
    is_otcfeed = (
        cfg is not None and getattr(cfg, "provider", "") == PROVIDER_OTCFEED
    ) or source.startswith("otcfeed")
    if is_otcfeed:
        delay_min = int(getattr(cfg, "data_delay_min", 15) if cfg is not None else 15)
        lines.append(
            f"Источник данных: OTCFeed, задержка {delay_min} мин "
            f"({source}) - это НЕ котировки реального времени"
        )
    else:
        lines.append(
            f"Источник данных: {source} ({'живой поток' if source == 'sse' else 'REST-опрос'})"
        )
    payout = getattr(signal, "payout", None)
    if payout is None:
        lines.append(f"Выплата: {PAYOUT_UNAVAILABLE}")
    else:
        lines.append(f"Выплата: {float(payout):.0f}%")
    lines.append("")
    lines.append("Бот не торгует и не гарантирует прибыль.")
    return _clip("\n".join(lines))


class _SignalRow:
    """Сигнал, собранный из строки таблицы ``signals``."""

    def __init__(self, row: dict) -> None:
        self.pair = row.get("pair", "")
        self.direction = row.get("direction", "")
        self.entry_ts = int(row.get("entry_ts") or 0)
        self.expiry_ts = int(row.get("expiry_ts") or 0)
        self.timeframe = int(row.get("timeframe") or 0)
        self.score = float(row.get("score") or 0.0)
        self.strength_label = row.get("strength_label") or ""
        self.confirmations = _loads(row.get("confirmations"))
        self.reasons = _loads(row.get("reasons"))
        self.data_age_sec = row.get("data_age_sec")
        self.data_source = row.get("data_source") or "poll"
        self.latency_ms = row.get("latency_ms")
        self.quote_age_ms = row.get("quote_age_ms")
        self.payout = row.get("payout")
        self.entry_price = row.get("entry_price")


def _loads(value: Any) -> list[str]:
    """Строка JSON со списком -> список строк."""
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v) for v in value]
    try:
        data = json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return []
    if isinstance(data, list):
        return [str(v) for v in data]
    return []


def render_manual_stats(manual: dict | None) -> list[str]:
    """Блок статистики по ручной разметке (кнопки 🟢/🔴)."""
    manual = manual or {}
    if not manual.get("signals"):
        return []
    lines = ["", "<b>Ручная разметка (🟢/🔴)</b>"]
    lines.append(
        f"Всего сигналов: {manual.get('signals', 0)} · "
        f"размечено вручную: {manual.get('marked', 0)} · "
        f"без отметки: {manual.get('unmarked', 0)}"
    )
    lines.append(
        f"🟢 выигрышей: {manual.get('wins', 0)} · 🔴 проигрышей: {manual.get('losses', 0)}"
    )
    lines.append(f"Winrate (по ручной разметке): {_pct(manual.get('winrate'))}")
    pnl = manual.get("pnl_units")
    if pnl is None:
        lines.append("P&L в единицах ставки: неизвестен (нет данных о выплате)")
    else:
        lines.append(f"P&L в единицах ставки: {float(pnl):+.2f}")
    for title, key in (
        ("По парам", "by_pair"),
        ("По таймфреймам", "by_timeframe"),
        ("По направлению", "by_direction"),
    ):
        groups = manual.get(key) or {}
        if not groups:
            continue
        parts = []
        for name, row in groups.items():
            label = name
            if key == "by_timeframe":
                try:
                    label = tf_label(int(name))
                except (TypeError, ValueError):
                    label = str(name)
            parts.append(f"{label}: {row.get('signals', 0)} шт., winrate {_pct(row.get('winrate'))}")
        lines.append(f"{title}: " + "; ".join(parts))
    lines.append("Разметка ставится один раз на сигнал - повторное нажатие ничего не меняет.")
    return lines


def render_signal_row(row: dict, utc_offset: int = 7200) -> str:
    """Текст сигнала по строке из базы (для автоматической рассылки)."""
    return render_signal(_SignalRow(row), None, utc_offset)


def render_no_signal(reasons: Sequence[str], next_step: str = "") -> str:
    """Честное объяснение, почему сигнала нет."""
    lines = ["🤫 <b>Сигнала сейчас нет</b>", ""]
    lines.append("Причины:")
    lines.extend(_bullet_list(reasons) or ["—"])
    if next_step:
        lines.append("")
        lines.append(f"Что делать: {next_step}")
    return "\n".join(lines)


def render_history(rows: Sequence[dict], utc_offset: int = 7200, limit: int = 10) -> str:
    """История сигналов."""
    if not rows:
        return (
            "📋 <b>История сигналов</b>\n\n"
            "Сигналов пока нет. Это нормально: бот молчит, пока индикаторы не сойдутся.\n"
            "Проверить текущий вердикт можно кнопкой «🟢 Получить BUY» или командой /analyze."
        )
    lines = [f"📋 <b>История сигналов</b> (последние {min(limit, len(rows))})", ""]
    for row in rows[:limit]:
        direction = human_direction(row.get("direction", ""))
        score = float(row.get("score") or 0.0)
        tf = int(row.get("timeframe") or 0)
        outcome = row.get("outcome")
        outcome_txt = {"UP": "✅ вверх", "DOWN": "❌ вниз"}.get(outcome, "⏳ исход ещё не наступил")
        manual = row.get("user_result")
        if manual:
            outcome_txt += f" · вручную: {'🟢 выигрыш' if manual == 'UP' else '🔴 проигрыш'}"
        confirmations = _loads(row.get("confirmations"))
        count = len(confirmations)
        lines.append(
            f"{direction_emoji(direction)} <b>{direction}</b> · {row.get('pair', '')} · {tf_label(tf)} · "
            f"балл {score:.1f}"
        )
        lines.append(
            f"   {fmt_ts(row.get('entry_ts'), utc_offset)} · подтверждений: {count} · {outcome_txt}"
        )
        lines.append(f"   возраст данных на момент сигнала: {fmt_age(row.get('data_age_sec'))}")
    lines.append("")
    lines.append("Балл - технический, не вероятность выигрыша.")
    return _clip("\n".join(lines))


def _pct(value: float | None) -> str:
    """Процент только если данные есть."""
    if value is None:
        return "—"
    return f"{float(value) * 100:.1f}%"


def render_stats(stats: dict, days: int = 30, utc_offset: int = 7200) -> str:
    """Статистика: только по фактическим данным базы."""
    total = stats.get("total") or {}
    profitability = stats.get("profitability") or {}
    lines = [f"📈 <b>Статистика сигналов</b> (за {days} дн.)", ""]

    if not total.get("signals"):
        lines.append("Сигналов в базе пока нет - нечего показывать.")
        lines.append("Как только бот найдёт сигнал, здесь появятся цифры.")
        return "\n".join(lines)

    lines.append(f"Всего сигналов: {total.get('signals', 0)}")
    lines.append(f"С исходом: {total.get('resolved', 0)} · без исхода: {total.get('pending', 0)}")
    lines.append(f"Побед: {total.get('wins', 0)} · проигрышей: {total.get('losses', 0)}")
    lines.append(f"Winrate: {_pct(total.get('winrate'))}")
    avg_score = total.get("avg_score")
    lines.append(f"Средний балл: {avg_score:.1f}" if avg_score is not None else "Средний балл: —")
    pf = total.get("profit_factor")
    if pf is not None and pf != float("inf"):
        lines.append(f"Profit factor: {float(pf):.2f}")
    expectancy = total.get("expectancy")
    if expectancy is not None:
        lines.append(f"Expectancy (ед./сигнал): {float(expectancy):+.3f}")

    lines.append("")
    lines.append(f"Прибыльность: {profitability.get('note') or PAYOUT_UNAVAILABLE}")
    breakeven = profitability.get("breakeven_winrate")
    if breakeven is not None:
        lines.append(f"Безубыточная доля выигрышей: {float(breakeven) * 100:.1f}%")

    lines.append("")
    lines.append("<b>По периодам</b>")
    for label, key in (("день", "by_day"), ("неделя", "by_week"), ("месяц", "by_month")):
        groups = stats.get(key) or {}
        if not groups:
            lines.append(f"{label}: нет данных")
            continue
        items = list(groups.items())[-5:]
        parts = []
        for name, row in items:
            parts.append(f"{name} — {row.get('signals', 0)} сигн., winrate {_pct(row.get('winrate'))}")
        lines.append(f"{label}: " + "; ".join(parts))

    for title, key in (("По парам", "by_pair"), ("По таймфреймам", "by_timeframe"), ("По направлению", "by_direction")):
        groups = stats.get(key) or {}
        if not groups:
            continue
        lines.append("")
        lines.append(f"<b>{title}</b>")
        for name, row in groups.items():
            label = name
            if key == "by_timeframe":
                try:
                    label = tf_label(int(name))
                except (TypeError, ValueError):
                    label = str(name)
            lines.append(
                f"• {label}: {row.get('signals', 0)} сигн., исходов {row.get('resolved', 0)}, "
                f"winrate {_pct(row.get('winrate'))}"
            )

    lines.append("")
    lines.append("Проценты показаны только там, где есть реальные исходы сигналов.")
    return _clip("\n".join(lines))


def render_stats_with_manual(stats: dict, days: int = 30, manual: dict | None = None) -> str:
    """Статистика + блок по ручной разметке."""
    text = render_stats(stats, days)
    extra = render_manual_stats(manual)
    if not extra:
        return text
    return text + "\n" + "\n".join(extra)


def render_settings(state: UserState, cfg: Config, mode: str | None = None) -> str:
    """Текст раздела настроек."""
    mode = mode or cfg.mode
    live_txt = {"auto": "auto - бот сам выбирает по тарифу", "free": "free - только REST-опрос",
                "lite": "lite - живой поток"}.get(state.live_mode, state.live_mode)
    lines = [
        "⚙️ <b>Настройки</b>",
        "",
        f"Режим данных (LIVE_MODE): {live_txt}",
        f"Текущая пара: {state.pair}",
        f"Текущий таймфрейм: {tf_label(state.timeframe)}",
        f"Автоматическая рассылка сигналов: {'включена' if state.auto_broadcast else 'выключена'}",
        f"Автоматический анализ: {'включён' if state.analysis_running else 'выключен'}",
        f"Режим работы сейчас: {describe_mode_text(mode, state.live_mode)}",
        "",
        "Смена режима вступает в силу при следующем перезапуске сервиса.",
    ]
    return "\n".join(lines)


def render_plans() -> str:
    """Справка по тарифам."""
    return _clip(
        "💳 <b>Тарифы OTCharts</b>\n"
        "\n"
        "<b>Free</b> (сейчас)\n"
        "• 200 запросов на первый месяц, дальше не продлеваются;\n"
        "• обновление данных примерно раз в 4,5 часа;\n"
        "• нет живого потока, поэтому нет автоматической рассылки сигналов;\n"
        "• выплаты недоступны - прибыльность не рассчитывается.\n"
        "\n"
        "<b>Lite</b> ($15/мес, покупает пользователь)\n"
        "• живой SSE-поток: сигнал сразу после закрытия бара;\n"
        "• автоматическая рассылка сигналов в чат;\n"
        "• доступны выплаты - появляется расчёт прибыльности и безубыточной доли.\n"
        "\n"
        "Бот никогда не покупает подписку сам: это делается на otcharts.com вручную."
    )


def render_preflight(report: Any) -> str:
    """Результат проверки ключа и бота (значения секретов не печатаются)."""
    lines = ["🩺 <b>Проверка ключа и бота</b>", ""]
    checks = getattr(report, "checks", []) or []
    for check in checks:
        mark = "✅" if getattr(check, "ok", False) else "❌"
        detail = getattr(check, "detail", "") or ""
        lines.append(f"{mark} {getattr(check, 'name', '')}" + (f" — {detail}" if detail else ""))
    if not checks:
        lines.append("Проверка не дала результата.")
    ok = bool(getattr(report, "ok", False))
    lines.append("")
    lines.append("Итог: всё в порядке" if ok else "Итог: есть проблемы (смотрите строки выше)")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# кнопки
# ---------------------------------------------------------------------------
def main_menu_keyboard(state: UserState) -> InlineKeyboardMarkup:
    """Главное меню."""
    rows = [
        [
            InlineKeyboardButton(text="🚀 Начать анализ", callback_data=make_callback("analyze_toggle")),
            InlineKeyboardButton(text="📊 Выбрать пару", callback_data=make_callback("pair_menu")),
        ],
        [
            InlineKeyboardButton(text="⏱ Выбрать таймфрейм", callback_data=make_callback("tf_menu")),
        ],
        [
            InlineKeyboardButton(
                text="🟢 Получить BUY", callback_data=make_callback("signal", "buy")
            ),
            InlineKeyboardButton(
                text="🔴 Получить SELL", callback_data=make_callback("signal", "sell")
            ),
        ],
        [
            InlineKeyboardButton(text="📋 История сигналов", callback_data=make_callback("history")),
            InlineKeyboardButton(text="📈 Статистика", callback_data=make_callback("stats", "30")),
        ],
        [
            InlineKeyboardButton(text="⚙️ Настройки", callback_data=make_callback("settings")),
            InlineKeyboardButton(text="❓ Помощь", callback_data=make_callback("help")),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def pair_menu_keyboard(symbols: Sequence[str], current: str | None = None) -> InlineKeyboardMarkup:
    """Кнопки выбора пары."""
    rows = []
    for symbol in symbols[:20]:
        mark = "✅ " if symbol == current else ""
        rows.append(
            [InlineKeyboardButton(text=f"{mark}{symbol}", callback_data=make_callback("pair", symbol))]
        )
    rows.append(
        [InlineKeyboardButton(text="⬅️ Назад", callback_data=make_callback("menu"))]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def tf_menu_keyboard(current: int | None = None) -> InlineKeyboardMarkup:
    """Кнопки выбора таймфрейма."""
    row1 = []
    row2 = []
    for tf, label in tf_options():
        mark = "✅ " if tf == current else ""
        button = InlineKeyboardButton(
            text=f"{mark}{label}", callback_data=make_callback("tf", str(tf))
        )
        (row1 if len(row1) < 3 else row2).append(button)
    rows = [row1, row2]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=make_callback("menu"))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def stats_menu_keyboard() -> InlineKeyboardMarkup:
    """Выбор периода статистики."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="За день", callback_data=make_callback("stats", "1")),
                InlineKeyboardButton(text="За неделю", callback_data=make_callback("stats", "7")),
                InlineKeyboardButton(text="За месяц", callback_data=make_callback("stats", "30")),
            ],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data=make_callback("menu"))],
        ]
    )


def settings_keyboard(state: UserState) -> InlineKeyboardMarkup:
    """Кнопки настроек."""
    rows = [
        [
            InlineKeyboardButton(
                text=f"✅ auto" if state.live_mode == "auto" else "auto",
                callback_data=make_callback("live_mode", "auto"),
            ),
            InlineKeyboardButton(
                text=f"✅ free" if state.live_mode == "free" else "free",
                callback_data=make_callback("live_mode", "free"),
            ),
            InlineKeyboardButton(
                text=f"✅ lite" if state.live_mode == "lite" else "lite",
                callback_data=make_callback("live_mode", "lite"),
            ),
        ],
        [
            InlineKeyboardButton(text="⏱ Таймфрейм", callback_data=make_callback("tf_menu")),
            InlineKeyboardButton(text="📊 Пара", callback_data=make_callback("pair_menu")),
        ],
        [
            InlineKeyboardButton(
                text="🔔 Рассылка: вкл" if state.auto_broadcast else "🔕 Рассылка: выкл",
                callback_data=make_callback("toggle_broadcast"),
            ),
        ],
        [
            InlineKeyboardButton(
                text="🩺 Проверить ключ и бота", callback_data=make_callback("preflight")
            ),
            InlineKeyboardButton(text="💳 Тарифы", callback_data=make_callback("plans")),
        ],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data=make_callback("menu"))],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def back_keyboard() -> InlineKeyboardMarkup:
    """Кнопка «Назад» в меню."""
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data=make_callback("menu"))]]
    )


#: Сколько последних сигналов в истории получают кнопки разметки.
MARK_HISTORY_LIMIT = 5


def mark_row(signal_id: int, marked: str | None = None) -> list[InlineKeyboardButton]:
    """Ряд кнопок 🟢 UP / 🔴 DOWN для одного сигнала."""
    signal_id = int(signal_id)
    up = InlineKeyboardButton(
        text="🟢 UP" + (" ✅" if marked == "UP" else ""),
        callback_data=make_callback("mark", f"{signal_id}:UP"),
    )
    down = InlineKeyboardButton(
        text="🔴 DOWN" + (" ✅" if marked == "DOWN" else ""),
        callback_data=make_callback("mark", f"{signal_id}:DOWN"),
    )
    return [up, down]


def signal_mark_keyboard(signal_id: int, marked: str | None = None) -> InlineKeyboardMarkup:
    """Клавиатура фиксации исхода трейда для карточки сигнала."""
    rows = [mark_row(signal_id, marked)]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=make_callback("menu"))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def history_mark_keyboard(rows: Sequence[dict]) -> InlineKeyboardMarkup:
    """Клавиатура фиксации исходов для последних сигналов истории."""
    keyboard_rows = []
    for row in list(rows)[:MARK_HISTORY_LIMIT]:
        if not row.get("id"):
            continue
        keyboard_rows.append(mark_row(int(row["id"]), row.get("user_result")))
    if not keyboard_rows:
        keyboard_rows = [[InlineKeyboardButton(text="⬅️ Назад", callback_data=make_callback("menu"))]]
    else:
        keyboard_rows.append(
            [InlineKeyboardButton(text="⬅️ Назад", callback_data=make_callback("menu"))]
        )
    return InlineKeyboardMarkup(inline_keyboard=keyboard_rows)


def stats_period_keyboard() -> InlineKeyboardMarkup:
    """Алиас для единообразия."""
    return stats_menu_keyboard()


def tf_label_for(tf: int) -> str:
    """Подпись таймфрейма (совместимость со старыми импортами)."""
    return tf_label(tf)


__all__ = [
    "UI_TIMEFRAMES",
    "Callback",
    "UserState",
    "back_keyboard",
    "default_state",
    "describe_mode_text",
    "fmt_age",
    "fmt_ts",
    "load_state",
    "history_mark_keyboard",
    "main_menu_keyboard",
    "mark_row",
    "render_manual_stats",
    "render_stats_with_manual",
    "signal_mark_keyboard",
    "make_callback",
    "pair_menu_keyboard",
    "parse_callback",
    "render_help",
    "render_history",
    "render_no_signal",
    "render_plans",
    "render_preflight",
    "render_settings",
    "render_signal",
    "render_signal_row",
    "render_start",
    "render_stats",
    "render_status_card",
    "save_state",
    "settings_keyboard",
    "stats_menu_keyboard",
    "tf_menu_keyboard",
]
