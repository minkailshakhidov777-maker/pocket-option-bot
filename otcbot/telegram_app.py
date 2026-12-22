"""Telegram interface (aiogram 3, long polling).

Полноценный интерфейс бота поверх аналитического ядра: кнопки, разовые
сигналы, история, статистика, настройки. Состояние (пара, таймфрейм, режим)
хранится в SQLite, поэтому переживает перезапуск на Railway.

Без токена бота модуль работает в dry-run режиме: ответы печатаются в stdout.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Sequence

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from .analysis import analyze_pair, available_symbols, next_poll_minutes
from .candles import tf_label
from .config import PROVIDER_OTCFEED, Config, db_path, load_config
from .otcharts import OtChartsClient, OtChartsError
from .providers import build_provider
from .outcomes import resolve_outcomes
from .preflight import run_preflight_async
from .quality import build_snapshot
from .storage import Storage
from .tg_ui import (
    UserState,
    back_keyboard,
    describe_mode_text,
    load_state,
    main_menu_keyboard,
    pair_menu_keyboard,
    parse_callback,
    render_help,
    render_history,
    render_no_signal,
    render_plans,
    render_preflight,
    render_settings,
    render_signal,
    render_signal_row,
    render_start,
    render_stats_with_manual,
    render_status_card,
    save_state,
    settings_keyboard,
    signal_mark_keyboard,
    history_mark_keyboard,
    stats_menu_keyboard,
    tf_menu_keyboard,
)

log = logging.getLogger(__name__)

TF_ALIASES = {
    "m1": 60, "1m": 60, "60": 60,
    "m2": 120, "2m": 120, "120": 120,
    "m3": 180, "3m": 180, "180": 180,
    "m5": 300, "5m": 300, "300": 300,
    "m15": 900, "15m": 900, "900": 900,
}

CHAT_IDS_KEY = "ui_chat_ids"


def parse_tf(raw: str | None) -> int | None:
    if not raw:
        return None
    return TF_ALIASES.get(raw.strip().lower())


@dataclass
class BotContext:
    cfg: Config
    storage: Storage
    usage_provider: Callable[[], Awaitable[dict | None]] | None = None
    started_at: float = field(default_factory=time.time)
    online: bool = False
    reconnects: int = 0
    errors: int = 0
    last_usage: dict | None = None
    chat_ids: set[int] = field(default_factory=set)

    async def usage(self) -> dict | None:
        if self.usage_provider is not None:
            try:
                self.last_usage = await self.usage_provider()
            except OtChartsError as exc:
                log.warning("usage fetch failed: %s", exc)
                self.last_usage = None
        return self.last_usage

    # -- чаты, которым шлём автоматическую рассылку ----------------------
    async def load_chat_ids(self) -> None:
        raw = await self.storage.get_meta(CHAT_IDS_KEY)
        if not raw:
            return
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return
        if isinstance(data, list):
            self.chat_ids = {int(x) for x in data if str(x).lstrip("-").isdigit()}

    async def remember_chat(self, chat_id: int) -> None:
        if chat_id in self.chat_ids:
            return
        self.chat_ids.add(int(chat_id))
        await self.storage.set_meta(
            CHAT_IDS_KEY, json.dumps(sorted(self.chat_ids), ensure_ascii=False)
        )


async def _usage_provider(cfg: Config) -> dict:
    provider = build_provider(cfg)
    async with provider as client:
        return await provider.fetch_usage()


# -- text rendering ------------------------------------------------------
def render_status(ctx: BotContext | None, snap) -> str:
    errors = getattr(ctx, "errors", 0) if ctx is not None else 0
    lines = [
        "== otcbot status ==",
        f"mode: {snap.mode}   venue: {snap.venue}   symbols: {', '.join(snap.symbols)}",
        f"collector online: {'yes' if snap.online else 'no'}",
    ]
    provider_name = getattr(snap, "provider", None) or "otcharts"
    if provider_name == PROVIDER_OTCFEED:
        delay_min = int(getattr(snap, "data_delay_min", 15) or 15)
        lines.append(
            f"provider: {provider_name}   broker: {getattr(snap, 'broker', '?')}   "
            f"data delay: {delay_min} min (delayed data, not real-time quotes)"
        )
    else:
        lines.append(f"provider: {provider_name}")
    accounts = list(getattr(snap, "accounts", None) or [])
    accounts_count = int(getattr(snap, "accounts_count", 0) or 0)
    if provider_name == PROVIDER_OTCFEED:
        lines.append(f"accounts: {accounts_count}")
        lines.append(f"tracked pairs: {len(snap.symbols)} ({', '.join(snap.symbols)})")
        if accounts:
            for acc in accounts:
                lines.append(
                    "  account #{idx}: charts {used}/{limit} (left {left}), "
                    "requests {req}/{rlimit} (left {rleft}){ex}".format(
                        idx=acc.get("index", 0) + 1,
                        used=acc.get("charts_used", 0),
                        limit=acc.get("charts_limit", 5),
                        left=acc.get("charts_remaining", 0),
                        req=acc.get("requests_used", 0),
                        rlimit=acc.get("requests_limit", 0),
                        rleft=acc.get("requests_remaining", 0),
                        ex=" [daily limit reached]" if acc.get("exhausted") else "",
                    )
                )
        else:
            lines.append("  accounts: no pool state yet (first poll not finished)")
        modes = dict(getattr(snap, "source_modes", None) or {})
        preview_pairs = [s for s in snap.symbols if modes.get(s) == "preview"]
        for pair in snap.symbols:
            state = "preview" if modes.get(pair) == "preview" else "key"
            lines.append(f"  source mode: {pair} = {state}")
        if preview_pairs:
            lines.append(
                "  preview = public demo tier of OTCFeed (no key): 120 bars per "
                "request, 15 min delay, no payouts"
            )
            lines.append(
                "  preview pairs may have fewer than 60 closed bars per timeframe "
                "- no signal for that timeframe until history accumulates"
            )
        else:
            lines.append("  source mode: key (all pairs)")
    if snap.age_sec is not None:
        lines.append(f"data age: {snap.age_sec:.0f}s")
    if snap.last_tick_price is not None:
        lines.append(f"last tick: {snap.last_tick_price} (bar time {snap.last_tick_time}, age {snap.age_sec:.1f}s)")
    else:
        lines.append("last tick: no data in the database")
    lines.append(f"stale: {'yes' if snap.stale else 'no'}")
    if snap.delay.samples:
        lines.append(
            f"delay: last {snap.delay.last_delay:.2f}s, median {snap.delay.median:.2f}s, p95 {snap.delay.p95:.2f}s"
        )
    else:
        lines.append("delay: no samples yet")
    lines.append(f"reconnects: {snap.reconnects}   errors: {errors}   dropped events: {snap.dropped_events}")
    if snap.uptime_sec is not None:
        lines.append(f"uptime: {snap.uptime_sec / 60:.1f} min")
    usage = snap.usage or (ctx.last_usage if ctx is not None else None)
    if usage:
        req = usage.get("requests", {})
        streams = usage.get("streams", {})
        lines.append(
            "plan: {plan}  requests {used}/{quota} (remaining {rem}), streams {open}/{limit}".format(
                plan=usage.get("planName") or usage.get("plan") or "?",
                used=req.get("used", "?"),
                quota=req.get("quota", "?"),
                rem=req.get("remaining", "?"),
                open=streams.get("open", "?"),
                limit=streams.get("limit", "?"),
            )
        )
    else:
        lines.append("plan/usage: unavailable (no API key or request failed)")
    if snap.note:
        lines.append(f"note: {snap.note}")
    return "\n".join(lines)


def render_quality(ctx: BotContext | None, snap) -> str:
    errors = getattr(ctx, "errors", 0) if ctx is not None else 0
    lines = ["== data quality =="]
    d = snap.delay
    lines.append(f"delay samples: {d.samples}")
    if d.samples:
        lines.append(
            f"  last={d.last_delay:.2f}s median={d.median:.2f}s p95={d.p95:.2f}s max={d.max:.2f}s"
        )
    if snap.rtt_estimate is not None:
        lines.append(f"  rtt estimate (min delay): {snap.rtt_estimate:.2f}s")
    lines.append(f"reconnects: {snap.reconnects}  errors: {errors}  dropped: {snap.dropped_events}")
    lines.append("gaps per timeframe (own candles):")
    for key, report in (snap.gaps or {}).items():
        cov = report.get("coverage")
        cov_txt = f"{cov * 100:.1f}%" if cov is not None else "n/a"
        lines.append(
            f"  {key}: bars={report.get('bars')} missing={report.get('missing_bars')} coverage={cov_txt}"
        )
    counters = snap.counters or {}
    if counters:
        lines.append("counters: " + ", ".join(f"{k}={v:g}" for k, v in counters.items()))
    return "\n".join(lines)


def render_price(ctx: BotContext, snap) -> str:
    if snap.last_tick_price is None:
        return (
            f"no price yet for {', '.join(snap.symbols)}. "
            "On the free tier the collector polls /v1/candles; the first poll happens after the start."
        )
    return (
        f"{', '.join(snap.symbols)}: {snap.last_tick_price}\n"
        f"bar time (broker clock): {snap.last_tick_time}\n"
        f"age: {snap.age_sec:.1f}s   stale: {'yes' if snap.stale else 'no'}"
    )


def render_candles(rows: list[dict], symbol: str, tf: int) -> str:
    if not rows:
        return f"no candles for {symbol} {tf_label(tf)} yet (run the collector or 'backfill')"
    lines = [f"== {symbol} {tf_label(tf)} (last {len(rows)}) =="]
    for row in rows:
        lines.append(
            "{time}  O={o:.5f} H={h:.5f} L={l:.5f} C={c:.5f} vol={v:g} [{src}]".format(
                time=row["time"],
                o=row["open"],
                h=row["high"],
                l=row["low"],
                c=row["close"],
                v=row.get("volume") or 0,
                src=row.get("source", "?"),
            )
        )
    return "\n".join(lines)


def render_db(snap) -> str:
    counts = snap.db_counts or {}
    lines = ["== database =="]
    for key, value in counts.items():
        lines.append(f"{key}: {value}")
    lines.append("ticks = raw quotes, candles = aggregated bars (own + REST backfill)")
    return "\n".join(lines)


def render_menu(state: UserState, cfg: Config) -> str:
    """Короткий текст главного меню."""
    return (
        "🤖 <b>Pocket Option OTC — аналитика</b>\n"
        f"\nВыбрано: <b>{state.pair}</b> · {tf_label(state.timeframe)}\n"
        f"Режим: {describe_mode_text(cfg.mode, state.live_mode)}\n"
        "\nВыберите действие кнопками ниже."
    )


# -- handlers ------------------------------------------------------------
def register_handlers(dp: Dispatcher, ctx: BotContext) -> None:
    """Подключить команды и inline-кнопки."""

    async def snapshot():
        return await build_snapshot(
            ctx.storage,
            ctx.cfg,
            online=ctx.online,
            reconnects=ctx.reconnects,
            errors=ctx.errors,
            started_at=ctx.started_at,
            usage=await ctx.usage(),
        )

    async def state() -> UserState:
        return await load_state(ctx.storage, ctx.cfg)

    async def send(event: Any, text: str, keyboard: InlineKeyboardMarkup | None = None) -> None:
        """Ответить на сообщение или нажатие кнопки."""
        if isinstance(event, CallbackQuery):
            await event.answer()
            message = event.message
        else:
            message = event
        if message is None:
            return
        try:
            await message.edit_text(text, reply_markup=keyboard)
            return
        except Exception:  # сообщение не изменилось или недоступно для правки
            pass
        try:
            await message.answer(text, reply_markup=keyboard)
        except Exception as exc:  # pragma: no cover - сетевые ошибки Telegram
            log.warning("не удалось отправить сообщение: %s", exc)

    async def show_menu(event: Any) -> None:
        st = await state()
        await send(event, render_menu(st, ctx.cfg), main_menu_keyboard(st))

    async def show_signal(event: Any, wanted: str | None) -> None:
        """Разовый сигнал по выбранной паре и ТФ."""
        st = await state()
        await resolve_outcomes(ctx.storage, ctx.cfg, pair=st.pair)
        outcome = await analyze_pair(ctx.storage, ctx.cfg, st.pair, st.timeframe)
        if outcome.signal is None:
            text = render_no_signal(outcome.reasons, outcome.next_step)
            await send(event, text, main_menu_keyboard(st))
            return
        signal = outcome.signal
        text = render_signal(signal, ctx.cfg, ctx.cfg.utc_offset)
        if wanted and signal.direction.upper() != wanted.upper():
            text = (
                "ℹ️ Вы просили "
                f"{wanted.upper()}, но движок указывает в другую сторону "
                f"({signal.direction}). Показываю фактический вердикт.\n\n"
            ) + text
        signal_id = await _remember_signal(ctx, st, signal)
        if signal_id:
            await send(event, text, signal_mark_keyboard(signal_id))
        else:
            await send(event, text, main_menu_keyboard(st))

    async def mark_signal(event: Any, arg: str | None) -> None:
        """Зафиксировать ручную отметку исхода (🟢 UP / 🔴 DOWN)."""
        raw = str(arg or "").strip()
        if ":" not in raw:
            await event.answer("Некорректная отметка", show_alert=True)
            return
        raw_id, _, raw_result = raw.rpartition(":")
        try:
            signal_id = int(raw_id)
        except ValueError:
            await event.answer("Некорректный сигнал", show_alert=True)
            return
        result = raw_result.strip().upper()
        if result not in ("UP", "DOWN"):
            await event.answer("Некорректная отметка", show_alert=True)
            return
        try:
            outcome = await ctx.storage.mark_signal_result(signal_id, result)
        except Exception as exc:  # pragma: no cover - ошибки базы
            log.warning("не удалось сохранить отметку: %s", exc)
            await event.answer("Не удалось сохранить отметку", show_alert=True)
            return
        if not outcome.get("ok"):
            await event.answer("Сигнал не найден", show_alert=True)
            return
        if outcome.get("changed"):
            text = (
                "✅ Отметка сохранена: "
                + ("🟢 UP (выигрыш)" if result == "UP" else "🔴 DOWN (проигрыш)")
                + f"\n\nSignal #{signal_id}"
            )
        else:
            saved = outcome.get("result")
            text = (
                "ℹ️ Отметка уже была: "
                + ("🟢 UP" if saved == "UP" else "🔴 DOWN")
                + f"\n\nПовторное нажатие ничего не меняет."
            )
        await event.answer(text, show_alert=True)

    async def show_history(event: Any) -> None:
        st = await state()
        await resolve_outcomes(ctx.storage, ctx.cfg, pair=st.pair)
        rows = await ctx.storage.list_signals(limit=10)
        text = render_history(rows, ctx.cfg.utc_offset)
        text += (
            "\n\n<i>Отметьте результат трейда кнопками 🟢 UP / 🔴 DOWN "
            "(отметка ставится один раз на сигнал).</i>"
        )
        await send(event, text, history_mark_keyboard(rows))

    async def show_stats(event: Any, days: int) -> None:
        await resolve_outcomes(ctx.storage, ctx.cfg)
        stats = await ctx.storage.stats_over(days=days)
        manual = await ctx.storage.manual_stats(days=days)
        await send(event, render_stats_with_manual(stats, days, manual), stats_menu_keyboard())

    async def show_settings(event: Any) -> None:
        st = await state()
        await send(event, render_settings(st, ctx.cfg), settings_keyboard(st))

    async def show_pairs(event: Any) -> None:
        st = await state()
        symbols = await available_symbols(ctx.cfg, ctx.storage)
        await send(event, "📊 <b>Выберите пару</b>\n\n", pair_menu_keyboard(symbols, st.pair))

    async def show_tfs(event: Any) -> None:
        st = await state()
        await send(event, "⏱ <b>Выберите таймфрейм</b>\n\n", tf_menu_keyboard(st.timeframe))

    async def toggle_analysis(event: Any) -> None:
        st = await state()
        suspended = await ctx.storage.is_api_suspended()
        if ctx.cfg.mode != "sse":
            minutes = int(ctx.cfg.poll_interval_sec // 60)
            st.analysis_running = False
            await save_state(ctx.storage, st)
            if suspended:
                text = (
                    "🚀 <b>Автоматический анализ невозможен</b>\n\n"
                    "Провайдер закрыл доступ к API на этом тарифе (HTTP 402): "
                    "свежих котировок нет, следующий опрос ничего не изменит.\n\n"
                    "Что можно сделать:\n"
                    "• перейти на тариф Lite (💳 Тарифы в настройках) - там живой "
                    "поток и автоматическая рассылка;\n"
                    "• подождать, пока OTCharts вернёт бесплатный тариф.\n\n"
                    "Бот не торгует и не гарантирует прибыль."
                )
            else:
                text = (
                    "🚀 <b>Автоматический анализ недоступен на этом тарифе</b>\n\n"
                    "На тарифе Free данные приходят примерно раз в 4,5 часа (REST-опрос), "
                    "живого потока нет - автоматическая рассылка сигналов невозможна.\n"
                    f"Следующий опрос примерно через {minutes} мин.\n\n"
                    "Что можно сделать сейчас:\n"
                    "• нажать 🟢/🔴 и получить сигнал по свежим данным;\n"
                    "• перейти на тариф Lite (💳 Тарифы в настройках) - там включается "
                    "живой поток и автоматическая рассылка.\n\n"
                    "Бот не торгует и не гарантирует прибыль."
                )
            await send(event, text, main_menu_keyboard(st))
            return
        st.analysis_running = not st.analysis_running
        await save_state(ctx.storage, st)
        minutes = await next_poll_minutes(ctx.storage, ctx.cfg)
        text = render_status_card(
            st,
            ctx.cfg,
            mode=ctx.cfg.mode,
            next_poll_min=minutes,
            suspended=suspended,
        )
        await send(event, text, main_menu_keyboard(st))

    async def run_preflight(event: Any) -> None:
        report = await run_preflight_async(ctx.cfg)
        await send(event, render_preflight(report), back_keyboard())

    async def show_plans(event: Any) -> None:
        await send(event, render_plans(), back_keyboard())

    # -- команды ---------------------------------------------------------
    @dp.message(Command("start"))
    async def cmd_start(message: Message) -> None:
        await ctx.remember_chat(message.chat.id)
        st = await state()
        await message.answer(
            render_start(st, ctx.cfg, suspended=await ctx.storage.is_api_suspended()),
            reply_markup=main_menu_keyboard(st),
        )

    @dp.message(Command("help"))
    async def cmd_help(message: Message) -> None:
        st = await state()
        await message.answer(render_help(), reply_markup=main_menu_keyboard(st))

    @dp.message(Command("menu"))
    async def cmd_menu(message: Message) -> None:
        await show_menu(message)

    @dp.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        text = render_status(ctx, await snapshot())
        if await ctx.storage.is_api_suspended():
            text += (
                "\nAPI SUSPENDED: доступ к котировкам закрыт тарифом (HTTP 402), "
                "свежих данных нет."
            )
        await message.answer(text)

    @dp.message(Command("price"))
    async def cmd_price(message: Message) -> None:
        await message.answer(render_price(ctx, await snapshot()))

    @dp.message(Command("quality"))
    async def cmd_quality(message: Message) -> None:
        await message.answer(render_quality(ctx, await snapshot()))

    @dp.message(Command("db"))
    async def cmd_db(message: Message) -> None:
        await message.answer(render_db(await snapshot()))

    @dp.message(Command("candles"))
    async def cmd_candles(message: Message) -> None:
        args = (message.text or "").split()
        tf = parse_tf(args[1] if len(args) > 1 else None)
        if tf is None:
            await message.answer("usage: /candles M1|M2|M3|M5|M15 [count]")
            return
        limit = 20
        if len(args) > 2:
            try:
                limit = max(1, min(200, int(args[2])))
            except ValueError:
                limit = 20
        st = await state()
        rows = await ctx.storage.candles(st.pair, tf, limit=limit)
        await message.answer(render_candles(rows, st.pair, tf))

    @dp.message(Command("signals"))
    async def cmd_signals(message: Message) -> None:
        await show_history(message)

    @dp.message(Command("history"))
    async def cmd_history(message: Message) -> None:
        await show_history(message)

    @dp.message(Command("stats"))
    async def cmd_stats(message: Message) -> None:
        await show_stats(message, 30)

    @dp.message(Command("analyze"))
    async def cmd_analyze(message: Message) -> None:
        await show_signal(message, None)

    @dp.message(Command("settings"))
    async def cmd_settings(message: Message) -> None:
        await show_settings(message)

    @dp.message(F.text)
    async def cmd_fallback(message: Message) -> None:
        st = await state()
        await message.answer(
            "Не понял команду. Вот что умеет бот:\n\n" + render_help(),
            reply_markup=main_menu_keyboard(st),
        )

    # -- inline-кнопки ---------------------------------------------------
    @dp.callback_query(F.data.startswith("ui:"))
    async def on_callback(callback: CallbackQuery) -> None:
        parsed = parse_callback(callback.data)
        if parsed is None:
            await callback.answer("Неизвестная кнопка", show_alert=True)
            return
        action = parsed.action
        arg = parsed.arg
        st = await state()
        if action == "menu":
            await show_menu(callback)
        elif action == "pair_menu":
            await show_pairs(callback)
        elif action == "pair":
            st.pair = arg
            await save_state(ctx.storage, st)
            await send(
                callback,
                f"✅ Пара выбрана: <b>{arg}</b>\n\nВыберите таймфрейм или запросите сигнал.",
                main_menu_keyboard(st),
            )
        elif action == "tf_menu":
            await show_tfs(callback)
        elif action == "tf":
            try:
                st.timeframe = int(arg)
            except ValueError:
                st.timeframe = ctx.cfg.signal_base_tf
            await save_state(ctx.storage, st)
            await send(
                callback,
                f"✅ Таймфрейм выбран: <b>{tf_label(st.timeframe)}</b>\n\nПара: {st.pair}",
                main_menu_keyboard(st),
            )
        elif action == "signal":
            wanted = "BUY" if arg.lower() == "buy" else "SELL"
            await show_signal(callback, wanted)
        elif action == "mark":
            await mark_signal(callback, arg)
        elif action == "history":
            await show_history(callback)
        elif action == "stats":
            try:
                days = int(arg)
            except ValueError:
                days = 30
            await show_stats(callback, days)
        elif action == "settings":
            await show_settings(callback)
        elif action == "live_mode":
            if arg in ("auto", "free", "lite"):
                st.live_mode = arg
                await save_state(ctx.storage, st)
                await ctx.storage.set_meta("live_mode", arg)
            await show_settings(callback)
        elif action == "toggle_broadcast":
            st.auto_broadcast = not st.auto_broadcast
            await save_state(ctx.storage, st)
            await show_settings(callback)
        elif action == "analyze_toggle":
            await toggle_analysis(callback)
        elif action == "preflight":
            await run_preflight(callback)
        elif action == "plans":
            await show_plans(callback)
        elif action == "help":
            await send(callback, render_help(), main_menu_keyboard(st))
        else:
            await callback.answer("Неизвестное действие", show_alert=True)


async def _remember_signal(ctx: BotContext, state: UserState, signal: Any) -> int | None:
    """Сохранить разовый сигнал в базу (без дублей по тому же бару)."""
    try:
        rows = await ctx.storage.list_signals(limit=1, pair=signal.pair)
        if rows and int(rows[0].get("entry_ts") or 0) == int(signal.entry_ts):
            return int(rows[0]["id"])
        return await ctx.storage.save_signal(signal)
    except Exception as exc:  # pragma: no cover - не ломаем интерфейс из-за базы
        log.warning("не удалось сохранить сигнал: %s", exc)
        return None


# -- автоматическая рассылка -------------------------------------------
async def broadcast_loop(bot: Bot, ctx: BotContext, interval: float = 20.0) -> None:
    """Рассылать новые сигналы в чат.

    Работает только в режиме sse (живой поток, тариф Lite): на Free данные
    обновляются раз в 4,5 часа и автоматики нет - об этом честно написано
    в интерфейсе.
    """
    last_id = await ctx.storage.max_signal_id()
    log.info("автоматическая рассылка: старт с сигнала #%d (режим %s)", last_id, ctx.cfg.mode)
    while True:
        await asyncio.sleep(interval)
        try:
            if ctx.cfg.mode != "sse":
                continue
            st = await load_state(ctx.storage, ctx.cfg)
            if not (st.analysis_running and st.auto_broadcast):
                continue
            rows = await ctx.storage.signals_after(last_id, limit=5)
            for row in rows:
                last_id = max(last_id, int(row["id"]))
                text = render_signal_row(row, ctx.cfg.utc_offset)
                for chat_id in sorted(ctx.chat_ids):
                    try:
                        await bot.send_message(chat_id, text)
                    except Exception as exc:  # pragma: no cover
                        log.warning("рассылка не удалась: %s", exc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover
            log.warning("ошибка рассылки: %s", exc)


# -- runners -------------------------------------------------------------
async def run_bot(cfg: Config, storage: Storage | None = None) -> None:
    """Запустить Telegram-бота (long polling)."""
    storage = storage or Storage(db_path(cfg))
    await storage.connect()
    provider = (lambda: _usage_provider(cfg)) if cfg.has_api_key else None
    ctx = BotContext(cfg=cfg, storage=storage, usage_provider=provider)
    await ctx.load_chat_ids()
    bot = Bot(token=cfg.telegram_token)
    dp = Dispatcher()
    register_handlers(dp, ctx)
    log.info("Telegram bot started (long polling)")
    broadcast = asyncio.create_task(broadcast_loop(bot, ctx))
    try:
        await dp.start_polling(bot)
    finally:
        broadcast.cancel()


async def run_dry(cfg: Config, storage: Storage | None = None) -> None:
    """Dry-run: печатаем ответы команд в stdout."""
    storage = storage or Storage(db_path(cfg))
    await storage.connect()
    provider = (lambda: _usage_provider(cfg)) if cfg.has_api_key else None
    ctx = BotContext(cfg=cfg, storage=storage, usage_provider=provider)

    async def snapshot():
        return await build_snapshot(
            ctx.storage, ctx.cfg, online=False, started_at=ctx.started_at, usage=await ctx.usage()
        )

    st = await load_state(ctx.storage, ctx.cfg)
    print("dry-run: no TELEGRAM_BOT_TOKEN configured, answers are printed to stdout")
    print(render_start(st, cfg))
    print(render_menu(st, cfg))
    print(render_status(ctx, await snapshot()))
    print(render_price(ctx, await snapshot()))
    print(render_quality(ctx, await snapshot()))
    print(render_db(await snapshot()))
    for tf in cfg.timeframes:
        rows = await storage.candles(st.pair, tf, limit=5)
        print(render_candles(rows, st.pair, tf))
    await storage.close()
