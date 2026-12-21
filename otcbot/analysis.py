"""Разовый анализ по данным из базы (то, что делают кнопки BUY/SELL).

Ядро анализа то же самое, что и в коллекторе (:class:`otcbot.signals.SignalEngine`),
здесь только добавлена честная диагностика: сколько данных, насколько они свежие
и что делать пользователю дальше.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Sequence

from .config import PROVIDER_OTCFEED, Config, signal_overrides
from .signals import Signal, SignalConfig, SignalEngine
from .storage import Storage

log = logging.getLogger(__name__)

#: Сколько свежих баров нужно аналитическому ядру.
MIN_BARS = 60


@dataclass
class AnalysisOutcome:
    """Результат разового анализа."""

    signal: Signal | None = None
    reasons: list[str] = field(default_factory=list)
    data_age_sec: float | None = None
    bars: int = 0
    last_bar_time: int | None = None
    next_step: str = ""
    stale: bool = False
    source: str = "poll"
    suspended: bool = False

    @property
    def has_data(self) -> bool:
        return self.bars > 0


def _signal_config(cfg: Config, pair: str, base_tf: int) -> SignalConfig:
    return SignalConfig(
        pair=pair,
        base_tf=base_tf,
        timeframes=tuple(cfg.timeframes),
        min_score=cfg.min_score,
        min_confirmations=cfg.min_confirmations,
        expiry_bars=cfg.expiry_bars,
        poll_interval_sec=cfg.poll_interval,
        max_data_age_sec=cfg.signal_max_data_age_sec,
        **signal_overrides(cfg),
    )


async def analyze_pair(
    storage: Storage,
    cfg: Config,
    pair: str,
    base_tf: int,
    now: float | None = None,
) -> AnalysisOutcome:
    """Посчитать сигнал по выбранной паре и таймфрейму."""
    now = now or time.time()
    outcome = AnalysisOutcome()
    windows: dict[int, list[dict]] = {}
    for tf in cfg.timeframes:
        bars = await storage.candles(pair, tf, limit=300)
        if bars:
            windows[tf] = bars
    if not windows:
        if await storage.is_api_suspended():
            outcome.suspended = True
            outcome.next_step = (
                "Данных нет и сейчас не будет: провайдер закрыл доступ к API "
                "на этом тарифе (HTTP 402). Нужен тариф Lite ($15/мес) или "
                "возврат бесплатного тарифа - бот подхватит данные сам."
            )
        else:
            outcome.next_step = (
                "Данных по инструменту ещё нет. Бот собирает их при старте; "
                "если база пустая, проверьте ключ OTCharts командой /status."
            )
        return outcome

    base_bars = windows.get(base_tf) or []
    outcome.bars = len(base_bars)
    if base_bars:
        last = base_bars[-1]
        outcome.last_bar_time = int(last["time"])
        outcome.data_age_sec = max(0.0, now - (int(last["time"]) + base_tf - cfg.utc_offset))
        age_limit = cfg.signal_max_data_age_sec or max(cfg.poll_interval * 2, base_tf * 4)
        outcome.stale = outcome.data_age_sec > age_limit

    engine = SignalEngine(_signal_config(cfg, pair, base_tf))
    result = engine.evaluate(windows, now=now)
    if result.signal is None:
        outcome.reasons = list(result.silence_reasons)
    else:
        signal = result.signal
        signal.data_source = (
            "sse"
            if cfg.mode == "sse"
            else ("otcfeed_poll" if cfg.provider == PROVIDER_OTCFEED else "poll")
        )
        if outcome.data_age_sec is not None:
            signal.data_age_sec = outcome.data_age_sec
        outcome.signal = signal
        outcome.reasons = list(signal.reasons)

    outcome.next_step = next_step_text(outcome, cfg)
    return outcome


def next_step_text(outcome: AnalysisOutcome, cfg: Config) -> str:
    """Что предложить пользователю дальше."""
    if not outcome.has_data:
        return outcome.next_step or (
            "Данных пока нет - дождитесь первого опроса или запустите сбор данных."
        )
    delay_note = ""
    if cfg.provider == PROVIDER_OTCFEED and cfg.data_delay_min:
        delay_note = (
            f" Источник: OTCFeed, данные с задержкой {cfg.data_delay_min} мин "
            "(это не котировки реального времени)."
        )
    if outcome.stale:
        minutes = int(cfg.poll_interval // 60)
        return (
            f"Данные устарели (старше {minutes} мин). "
            f"Следующий опрос примерно через {minutes} мин. "
            "Для данных в реальном времени нужен тариф Lite.{delay_note}"
        )
    if outcome.signal is None:
        return (
            "Сейчас вход не подтверждён - ждите следующего закрытия бара "
            f"или попробуйте другой таймфрейм.{delay_note}"
        )
    return (
        "Решение за вами: бот не торгует и не гарантирует прибыль." + delay_note
    )


async def next_poll_minutes(storage: Storage, cfg: Config, now: float | None = None) -> int | None:
    """Сколько минут до следующего опроса (None - неизвестно)."""
    now = now or time.time()
    raw = await storage.get_meta("last_poll_ts")
    if not raw:
        return None
    try:
        last = float(raw)
    except (TypeError, ValueError):
        return None
    delta = (last + cfg.poll_interval_sec) - now
    if delta <= 0:
        return 0
    return int(delta // 60) + 1


async def available_symbols(cfg: Config, storage: Storage | None = None) -> list[str]:
    """Список доступных OTC-инструментов.

    Сначала пробуем живые данные провайдера, при ошибке - список из конфигурации.
    """
    symbols: list[str] = []
    if cfg.has_api_key:
        try:
            if cfg.provider == PROVIDER_OTCFEED:
                symbols = await _otcfeed_symbols(cfg)
            else:
                from .otcharts import OtChartsClient

                async with OtChartsClient(
                    cfg.api_key, base_url=cfg.base_url, timeout=cfg.request_timeout
                ) as client:
                    payload = await client.fetch_symbols(cfg.venue)
                symbols = parse_symbols(payload)
        except Exception as exc:  # noqa: BLE001 - сеть/ключ не должны ломать меню
            log.warning("не удалось получить список инструментов: %s", exc)
    if not symbols:
        symbols = list(cfg.symbols)
    if not symbols:
        symbols = ["EURUSD_otc"]
    return symbols


async def _otcfeed_symbols(cfg: Config) -> list[str]:
    """OTC-инструменты выбранной книги (pocketoption / quotex).

    В OTCFeed PO-книга помечена префиксом ``po.``, Quotex - без него.
    Внутренние id остаются как раньше: ``EURUSD_otc``.
    """
    from .otcfeed import OtcfeedClient

    out: list[str] = []
    async with OtcfeedClient(
        cfg.otcfeed_api_key, base_url=cfg.otcfeed_base_url, timeout=cfg.request_timeout
    ) as client:
        items = await client.fetch_symbols()
    for item in items:
        remote = str(item.get("symbol") or "")
        if not remote:
            continue
        is_po = remote.startswith("po.")
        if cfg.broker == "pocketoption" and not is_po:
            continue
        if cfg.broker == "quotex" and is_po:
            continue
        internal = remote[3:] if is_po else remote
        if not internal.endswith("_otc"):
            # реальные forex-пары внутри книги PO нам не нужны
            continue
        if internal not in out:
            out.append(internal)
    return out


def parse_symbols(payload: Any) -> list[str]:
    """Достать имена инструментов из ответа /v1/symbols."""
    if not payload:
        return []
    items: Sequence[Any]
    if isinstance(payload, dict):
        for key in ("symbols", "data", "instruments", "items", "results"):
            value = payload.get(key)
            if isinstance(value, list):
                items = value
                break
        else:
            items = []
    elif isinstance(payload, list):
        items = payload
    else:
        items = []
    out: list[str] = []
    for item in items:
        name: str | None = None
        if isinstance(item, str):
            name = item
        elif isinstance(item, dict):
            for key in ("symbol", "name", "ticker", "code"):
                value = item.get(key)
                if isinstance(value, str) and value:
                    name = value
                    break
        if name and name not in out:
            out.append(name)
    return out
