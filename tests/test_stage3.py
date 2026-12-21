"""Тесты этапа 3: Telegram-интерфейс.

Покрываем: рендер текстов, разбор callback-ов, сохранение выбора пары и
таймфрейма в SQLite, статистику без payout и с пустой историей, а также
работу хендлеров через mock Telegram API (без реального токена).
"""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path

import pytest
from aiogram import Dispatcher
from aiogram.client.bot import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import AnswerCallbackQuery, EditMessageText, GetMe, SendMessage
from aiogram.types import (
    CallbackQuery,
    Chat,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)

from otcbot.analysis import analyze_pair
from otcbot.config import Config
from otcbot.outcomes import resolve_outcomes
from otcbot.signals import Signal
from otcbot.storage import Storage
from otcbot.telegram_app import BotContext, register_handlers
from otcbot.tg_ui import (
    UserState,
    load_state,
    make_callback,
    parse_callback,
    render_history,
    render_plans,
    render_settings,
    render_signal,
    render_start,
    render_stats,
    save_state,
)


# -- mock Telegram API ----------------------------------------------------
class MockSession(BaseSession):
    """Подменяет Telegram Bot API: всё отправленное попадает в ``calls``."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []

    async def close(self) -> None:  # pragma: no cover - не используется
        return None

    async def make_request(self, bot: Bot, method, timeout: int | None = None):
        self.calls.append(method)
        if isinstance(method, GetMe):
            return User(id=1, is_bot=True, first_name="Bot", username="test_bot")
        if isinstance(method, SendMessage):
            return Message(
                message_id=len(self.calls),
                date=dt.datetime.now(),
                chat=Chat(id=int(method.chat_id), type="private"),
                text=method.text,
            )
        if isinstance(method, EditMessageText):
            return Message(
                message_id=len(self.calls),
                date=dt.datetime.now(),
                chat=Chat(id=1, type="private"),
                text=method.text,
            )
        if isinstance(method, AnswerCallbackQuery):
            return True
        return True

    async def stream_content(self, url, headers=None, timeout=30, chunk_size=65536, raise_for_status=True):
        yield b""

    # -- помощники для проверок ------------------------------------------
    def texts(self) -> list[str]:
        return [m.text for m in self.calls if isinstance(m, (SendMessage, EditMessageText)) and m.text]


def make_bot() -> tuple[Bot, MockSession]:
    session = MockSession()
    bot = Bot(token="1234567:AAHtestTOKENtestTOKENtest", session=session)
    return bot, session


def make_update(update_id: int, text: str = "") -> Update:
    chat = Chat(id=555, type="private")
    user = User(id=555, is_bot=False, first_name="User")
    message = Message(
        message_id=update_id,
        date=dt.datetime.now(),
        chat=chat,
        from_user=user,
        text=text,
    )
    return Update(update_id=update_id, message=message)


def make_callback_update(update_id: int, data: str) -> Update:
    chat = Chat(id=555, type="private")
    user = User(id=555, is_bot=False, first_name="User")
    message = Message(message_id=update_id, date=dt.datetime.now(), chat=chat, from_user=user, text="")
    callback = CallbackQuery(
        id=str(update_id),
        from_user=user,
        chat_instance="ci",
        message=message,
        data=data,
    )
    return Update(update_id=update_id, callback_query=callback)


def make_cfg(tmp_path: Path) -> Config:
    return Config(
        api_key=None,
        telegram_token="1234567:AAHtestTOKENtestTOKENtest",
        db_path=str(tmp_path / "bot.sqlite3"),
        symbols=["EURUSD_otc"],
        mode="poll",
    )


# -- рендер ---------------------------------------------------------------
def test_render_start_explains_limits():
    state = UserState(pair="EURUSD_otc", timeframe=300)
    text = render_start(state, make_cfg(Path("/tmp")))
    assert "не торгует" in text
    assert "не гарантирует прибыль" in text
    assert "Lite" in text
    assert "Выбрать пару" in text
    assert "Выбрать таймфрейм" in text


def test_render_signal_is_honest_about_score_and_payout():
    class S:
        pair = "EURUSD_otc"
        direction = "BUY"
        entry_ts = 1_700_000_000
        expiry_ts = 1_700_000_900
        timeframe = 300
        score = 78.5
        strength_label = "хорошее"
        confirmations = ["EMA21>EMA50", "RSI>50"]
        reasons = ["тренд вверх", "импульс растёт"]
        data_age_sec = 95
        latency_ms = 1200
        quote_age_ms = 300
        data_source = "poll"
        payout = None
        entry_price = 1.10012

    text = render_signal(S())
    assert "BUY" in text and "EURUSD_otc" in text
    assert "78.5" in text
    assert "НЕ вероятность" in text
    assert "poll" in text
    assert "выплаты недоступны" in text.lower() or "недоступны" in text.lower()
    assert "1 мин 35 с" in text or "95" in text
    assert "Импульс" not in text  # причины в нижнем регистре как в ядре
    assert "тренд вверх" in text
    assert "EMA21>EMA50" in text


def test_render_history_empty_is_friendly():
    text = render_history([])
    assert "История сигналов" in text
    assert "Сигналов пока нет" in text
    assert "%" not in text


def test_render_stats_empty_history_has_no_percentages():
    text = render_stats({"total": {}, "profitability": {}}, 30)
    assert "Сигналов в базе пока нет" in text
    assert "%" not in text


def test_render_stats_without_payout_is_honest():
    stats = {
        "total": {
            "signals": 3,
            "resolved": 2,
            "wins": 1,
            "losses": 1,
            "pending": 1,
            "winrate": 0.5,
            "avg_score": 74.0,
            "profit_factor": 1.0,
            "expectancy": 0.0,
        },
        "profitability": {"note": "выплаты недоступны на этом тарифе - прибыльность не рассчитана"},
        "by_pair": {},
        "by_timeframe": {},
        "by_direction": {},
        "by_day": {},
        "by_week": {},
        "by_month": {},
    }
    text = render_stats(stats, 30)
    assert "50.0%" in text  # winrate есть - данные есть
    assert "прибыльность не рассчитана" in text
    assert "Безубыточная доля" not in text


def test_render_stats_pending_only_has_no_percentages():
    stats = {
        "total": {
            "signals": 2,
            "resolved": 0,
            "wins": 0,
            "losses": 0,
            "pending": 2,
            "winrate": None,
            "avg_score": 71.5,
        },
        "profitability": {},
        "by_pair": {},
    }
    text = render_stats(stats, 7)
    assert "Winrate: —" in text
    assert "%" not in text


def test_render_plans_mentions_lite_and_manual_purchase():
    text = render_plans()
    assert "Lite" in text
    assert "сам" in text  # бот не покупает подписку сам


def test_render_settings_shows_state():
    cfg = make_cfg(Path("/tmp"))
    state = UserState(pair="EURUSD_otc", timeframe=180, live_mode="lite", auto_broadcast=False)
    text = render_settings(state, cfg)
    assert "EURUSD_otc" in text
    assert "M3" in text
    assert "выключена" in text


# -- callback-ы -----------------------------------------------------------
def test_parse_callback_roundtrip():
    for action, arg in (("pair", "EURUSD_otc"), ("tf", "300"), ("signal", "buy"), ("stats", "30")):
        parsed = parse_callback(make_callback(action, arg))
        assert parsed is not None
        assert parsed.action == action
        assert parsed.arg == arg


def test_parse_callback_rejects_foreign_data():
    assert parse_callback(None) is None
    assert parse_callback("") is None
    assert parse_callback("other:1") is None
    assert parse_callback("ui:") is None


# -- состояние в SQLite ---------------------------------------------------
@pytest.mark.asyncio
async def test_state_survives_restart(tmp_path):
    cfg = make_cfg(tmp_path)
    storage = Storage(cfg.db_path)
    await storage.connect()
    state = await load_state(storage, cfg)
    state.pair = "GBPUSD_otc"
    state.timeframe = 900
    await save_state(storage, state)
    await storage.close()

    # "перезапуск": новое подключение к той же базе
    storage2 = Storage(cfg.db_path)
    await storage2.connect()
    state2 = await load_state(storage2, cfg)
    assert state2.pair == "GBPUSD_otc"
    assert state2.timeframe == 900
    await storage2.close()


@pytest.mark.asyncio
async def test_state_falls_back_on_broken_json(tmp_path):
    cfg = make_cfg(tmp_path)
    storage = Storage(cfg.db_path)
    await storage.connect()
    await storage.set_meta("ui_state", "{не json")
    state = await load_state(storage, cfg)
    assert state.pair == "EURUSD_otc"
    await storage.close()


# -- исходы сигналов ------------------------------------------------------
def make_signal(direction: str = "BUY") -> Signal:
    """Настоящий объект сигнала ядра (сохраняется как в боте)."""
    return Signal(
        pair="EURUSD_otc",
        direction=direction,
        entry_ts=1_700_000_000,
        expiry_ts=1_700_000_300,
        timeframe=300,
        score=80.0,
        strength_label="сильное",
        confirmations=["a"],
        reasons=["b"],
        data_age_sec=10,
        data_source="poll",
        latency_ms=None,
        quote_age_ms=None,
        payout=None,
        entry_price=1.1000,
    )


@pytest.mark.asyncio
async def test_resolve_outcomes_computes_up_and_down(tmp_path):
    cfg = make_cfg(tmp_path)
    storage = Storage(cfg.db_path)
    await storage.connect()

    sid = await storage.save_signal(make_signal("BUY"))
    await storage.upsert_candles(
        [
            {
                "symbol": "EURUSD_otc",
                "tf": 300,
                "time": 1_700_000_000,
                "open": 1.1,
                "high": 1.101,
                "low": 1.099,
                "close": 1.1005,
                "volume": 10,
                "tick_count": 5,
                "closed": 1,
                "source": "poll",
                "received_at": 1_700_000_310.0,
            }
        ]
    )
    resolved = await resolve_outcomes(storage, cfg, now=1_700_000_000 + 100_000)
    assert resolved == 1
    rows = await storage.list_signals(limit=5)
    assert rows[0]["outcome"] == "UP"  # close 1.1005 > entry 1.1000
    assert rows[0]["id"] == sid
    await storage.close()


@pytest.mark.asyncio
async def test_resolve_outcomes_skips_unclosed_bar(tmp_path):
    cfg = make_cfg(tmp_path)
    storage = Storage(cfg.db_path)
    await storage.connect()

    await storage.save_signal(make_signal("SELL"))
    resolved = await resolve_outcomes(storage, cfg, now=1_700_000_000 + 10)
    assert resolved == 0
    await storage.close()


@pytest.mark.asyncio
async def test_analyze_pair_without_data_explains_next_step(tmp_path):
    cfg = make_cfg(tmp_path)
    storage = Storage(cfg.db_path)
    await storage.connect()
    outcome = await analyze_pair(storage, cfg, "EURUSD_otc", 300)
    assert outcome.signal is None
    assert outcome.reasons is not None
    assert "Данных" in outcome.next_step or "данных" in outcome.next_step
    await storage.close()


# -- хендлеры через mock Telegram ---------------------------------------
@pytest.mark.asyncio
async def test_start_command_sends_menu(tmp_path):
    cfg = make_cfg(tmp_path)
    storage = Storage(cfg.db_path)
    await storage.connect()
    ctx = BotContext(cfg=cfg, storage=storage)
    dp = Dispatcher()
    register_handlers(dp, ctx)
    bot, session = make_bot()

    await dp.feed_update(bot, make_update(1, "/start"))
    texts = session.texts()
    assert texts
    assert "не торгует" in texts[0]
    assert any(isinstance(m, SendMessage) and m.reply_markup for m in session.calls)
    await storage.close()


@pytest.mark.asyncio
async def test_pair_and_timeframe_buttons_are_persisted(tmp_path):
    cfg = make_cfg(tmp_path)
    storage = Storage(cfg.db_path)
    await storage.connect()
    ctx = BotContext(cfg=cfg, storage=storage)
    dp = Dispatcher()
    register_handlers(dp, ctx)
    bot, session = make_bot()

    await dp.feed_update(bot, make_callback_update(1, make_callback("pair", "GBPUSD_otc")))
    await dp.feed_update(bot, make_callback_update(2, make_callback("tf", "900")))

    state = await load_state(storage, cfg)
    assert state.pair == "GBPUSD_otc"
    assert state.timeframe == 900

    # состояние переживает "перезапуск"
    storage2 = Storage(cfg.db_path)
    await storage2.connect()
    state2 = await load_state(storage2, cfg)
    assert state2.pair == "GBPUSD_otc"
    assert state2.timeframe == 900
    await storage2.close()
    await storage.close()


@pytest.mark.asyncio
async def test_callback_answer_is_sent(tmp_path):
    cfg = make_cfg(tmp_path)
    storage = Storage(cfg.db_path)
    await storage.connect()
    ctx = BotContext(cfg=cfg, storage=storage)
    dp = Dispatcher()
    register_handlers(dp, ctx)
    bot, session = make_bot()

    await dp.feed_update(bot, make_callback_update(1, make_callback("history")))
    assert any(isinstance(m, AnswerCallbackQuery) for m in session.calls)
    assert any("История сигналов" in t for t in session.texts())
    await storage.close()


@pytest.mark.asyncio
async def test_stats_button_works_with_empty_history(tmp_path):
    cfg = make_cfg(tmp_path)
    storage = Storage(cfg.db_path)
    await storage.connect()
    ctx = BotContext(cfg=cfg, storage=storage)
    dp = Dispatcher()
    register_handlers(dp, ctx)
    bot, session = make_bot()

    await dp.feed_update(bot, make_callback_update(1, make_callback("stats", "30")))
    texts = session.texts()
    assert any("Статистика" in t for t in texts)
    assert not any("%" in t for t in texts)
    await storage.close()


@pytest.mark.asyncio
async def test_settings_button_switches_live_mode(tmp_path):
    cfg = make_cfg(tmp_path)
    storage = Storage(cfg.db_path)
    await storage.connect()
    ctx = BotContext(cfg=cfg, storage=storage)
    dp = Dispatcher()
    register_handlers(dp, ctx)
    bot, session = make_bot()

    await dp.feed_update(bot, make_callback_update(1, make_callback("live_mode", "lite")))
    state = await load_state(storage, cfg)
    assert state.live_mode == "lite"
    assert await storage.get_meta("live_mode") == "lite"
    await storage.close()


@pytest.mark.asyncio
async def test_analyze_toggle_in_free_mode_explains_no_automation(tmp_path):
    cfg = make_cfg(tmp_path)
    storage = Storage(cfg.db_path)
    await storage.connect()
    ctx = BotContext(cfg=cfg, storage=storage)
    dp = Dispatcher()
    register_handlers(dp, ctx)
    bot, session = make_bot()

    await dp.feed_update(bot, make_callback_update(1, make_callback("analyze_toggle")))
    texts = "\n".join(session.texts())
    assert "автоматический" in texts.lower()
    assert "тариф" in texts.lower() or "Lite" in texts
    state = await load_state(storage, cfg)
    assert state.analysis_running is False
    await storage.close()


@pytest.mark.asyncio
async def test_signal_button_without_data_is_explained(tmp_path):
    cfg = make_cfg(tmp_path)
    storage = Storage(cfg.db_path)
    await storage.connect()
    ctx = BotContext(cfg=cfg, storage=storage)
    dp = Dispatcher()
    register_handlers(dp, ctx)
    bot, session = make_bot()

    await dp.feed_update(bot, make_callback_update(1, make_callback("signal", "buy")))
    texts = "\n".join(session.texts())
    assert "Сигнала сейчас нет" in texts
    await storage.close()


@pytest.mark.asyncio
async def test_help_and_commands_work(tmp_path):
    cfg = make_cfg(tmp_path)
    storage = Storage(cfg.db_path)
    await storage.connect()
    ctx = BotContext(cfg=cfg, storage=storage)
    dp = Dispatcher()
    register_handlers(dp, ctx)
    bot, session = make_bot()

    for idx, command in enumerate(("/help", "/status", "/price", "/candles M1 10", "/signals", "/stats", "/analyze"), start=1):
        await dp.feed_update(bot, make_update(idx, command))

    texts = "\n".join(session.texts())
    assert "Справка" in texts
    assert "otcbot status" in texts
    await storage.close()


@pytest.mark.asyncio
async def test_unknown_command_shows_help(tmp_path):
    cfg = make_cfg(tmp_path)
    storage = Storage(cfg.db_path)
    await storage.connect()
    ctx = BotContext(cfg=cfg, storage=storage)
    dp = Dispatcher()
    register_handlers(dp, ctx)
    bot, session = make_bot()

    await dp.feed_update(bot, make_update(1, "что это"))
    texts = "\n".join(session.texts())
    assert "Справка" in texts
    await storage.close()


def test_asyncio_marker_available():
    assert asyncio is not None
