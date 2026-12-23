"""Collector entry point.

Two modes:

* ``poll`` - REST polling of /v1/candles. Works on the free tier (200
  requests in the first month), but each request costs quota.
* ``sse``  - a held /v1/stream connection. Cheapest and lowest latency, but
  live streaming starts at API Lite ($15/month). On the free tier the API
  answers 4xx and we fall back to polling with a clear warning.

The collector writes ticks, candles and heartbeats into SQLite and never
produces trading signals.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import random
import time
from typing import Any

from .accounts import MODE_KEY, MODE_PREVIEW, STATE_KEY as ACCOUNTS_STATE_KEY

#: Ключ meta: время последнего опроса каждой пары (ротация OTCFeed).
LAST_POLLED_KEY = "otcfeed_last_polled"
from .backfill import backfill
from .candles import CandleAggregator, pseudo_ticks_from_bars
from .config import PROVIDER_OTCFEED, Config, db_path, load_config, signal_overrides
from .errors import ProviderError
from .live import PLAN_FREE, choose_mode, detect_plan, describe_mode
from .quality import DelayTracker, build_snapshot
from .providers import Provider, build_provider
from .quota import DailyQuota, QuotaManager
from .signals import Signal, SignalConfig, SignalEngine
from .otcharts import (
    OtChartsClient,
    OtChartsError,
    OtChartsPlanError,
    OtChartsRateLimitError,
    OtChartsSuspendedError,
)
from .otcfeed import OtcfeedDailyLimitError, OtcfeedError, OtcfeedRateLimitError
from .storage import Storage

log = logging.getLogger(__name__)


class Collector:
    def __init__(self, cfg: Config, storage: Storage | None = None) -> None:
        self.cfg = cfg
        self.storage = storage or Storage(db_path(cfg))
        self.tracker = DelayTracker(utc_offset=cfg.utc_offset)
        self.reconnects = 0
        self.errors = 0
        self.dropped = 0
        self.started_at = time.time()
        self._stop = asyncio.Event()
        self.last_tick_ts: int | None = None
        self.payout: float | None = None
        self._signal_cfg = SignalConfig(
            pair=cfg.symbols[0] if cfg.symbols else "EURUSD_otc",
            base_tf=cfg.signal_base_tf,
            timeframes=tuple(cfg.timeframes),
            min_score=cfg.min_score,
            min_confirmations=cfg.min_confirmations,
            expiry_bars=cfg.expiry_bars,
            poll_interval_sec=cfg.poll_interval,
            max_data_age_sec=cfg.signal_max_data_age_sec,
            **signal_overrides(cfg),
        )
        poll_tfs = cfg.poll_timeframes or [min(cfg.timeframes)]
        self.poll_agg = CandleAggregator([tf for tf in cfg.timeframes if tf not in poll_tfs])
        # В режиме preview провайдер отдаёт только 1m и 5m; остальные
        # таймфреймы (M2/M3/M15) агрегируем локально из минутных баров.
        # M5 в preview берём у провайдера напрямую - локальная агрегация
        # M5 перезаписала бы те же строки (symbol, 300, time).
        self.preview_tfs = (60, 300)
        self.preview_agg = CandleAggregator(
            [tf for tf in cfg.timeframes if tf not in self.preview_tfs]
        )
        # Провайдер котировок: OTCharts (по умолчанию) или OTCFeed.
        self.provider: Provider = build_provider(cfg)
        self.is_otcfeed = cfg.provider == PROVIDER_OTCFEED
        # Источники данных в базе: у OTCFeed свои, чтобы честно отличать
        # задержанные данные от живых.
        self.poll_source = "otcfeed_poll" if self.is_otcfeed else "otcharts_rest"
        self.own_source = "own_otcfeed_poll" if self.is_otcfeed else "own_poll"
        self.tick_source = "otcfeed_poll" if self.is_otcfeed else "poll_rest"
        # Источники данных режима preview (публичный демо-уровень провайдера).
        self.preview_source = "otcfeed_preview"
        self.preview_own_source = "own_otcfeed_preview"
        self.preview_tick_source = "otcfeed_preview"

    # -- helpers ----------------------------------------------------------
    def stop(self) -> None:
        self._stop.set()

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    def _warn_free_tier(self) -> None:
        if self.cfg.mode == "sse":
            log.warning(
                "MODE=sse requested: live streaming requires the paid API Lite plan ($15/month). "
                "On the free tier OTCharts refuses /v1/stream - switching to REST polling. "
                "Switching back requires the user's explicit confirmation to pay."
            )

    # -- poll mode --------------------------------------------------------
    async def run_poll(self) -> None:
        cfg = self.cfg
        poll_tfs = cfg.poll_timeframes or [min(cfg.timeframes)]
        quota = QuotaManager(self.storage, cfg.quota_warn_ratio)
        await quota.restore()
        daily: DailyQuota | None = None
        accounts = max(1, len(cfg.otcfeed_keys)) if self.is_otcfeed else 1
        if self.is_otcfeed:
            # OTCFeed Free: 50 запросов в сутки НА КЛЮЧ (сброс 00:00 UTC), 60 в
            # минуту. Каждый ключ ведёт свой счётчик в пуле аккаунтов (с запасом
            # reserve_ratio), а здесь - общий предохранитель на все аккаунты.
            daily = DailyQuota(
                self.storage, cfg.otcfeed_effective_request_limit * accounts
            )
            await daily.restore()
            await self._restore_account_state()
        # Расход квоты: 1 запрос на цикл (M1) + редкая проверка /v1/usage.
        cycles_per_month = 30 * 86400 / max(1, cfg.poll_interval)
        usage_checks = 30 * 86400 / max(1, cfg.usage_check_interval_sec)
        per_cycle = len(poll_tfs) * len(cfg.symbols)
        log.info(
            "poll mode: провайдер %s, %d symbol(s), базовый ТФ %s, интервал %ds, "
            "%d запрос(ов) на цикл, проверка квоты раз в %ds",
            cfg.provider,
            len(cfg.symbols),
            poll_tfs,
            cfg.poll_interval,
            per_cycle,
            cfg.usage_check_interval_sec,
        )
        last_polled: dict[str, float] = {}
        if self.is_otcfeed:
            last_polled = await self._restore_last_polled()
            budget = cfg.otcfeed_budget()
            log.warning(
                "OTCFeed: данные с задержкой %d мин, лимит %d запросов/сутки на ключ "
                "(рабочий потолок %d, %d аккаунт(ов) = %d запросов/сутки), "
                "лимит %d графиков/аккаунт, поток live недоступен на бесплатном тарифе; "
                "бюджет опроса: приоритетные пары %d каждые %ds, остальные %d каждые %ds "
                "= ~%.0f запросов/сутки (запас %.0f)",
                cfg.data_delay_min,
                cfg.otcfeed_daily_request_limit,
                cfg.otcfeed_effective_request_limit,
                accounts,
                budget["effective_limit_total"],
                cfg.otcfeed_charts_per_account,
                budget["priority_symbols"],
                budget["priority_interval_sec"],
                budget["normal_symbols"],
                budget["normal_interval_sec"],
                budget["planned_requests_per_day"],
                budget["headroom"],
            )
        else:
            log.info(
                "расчётный расход: ~%.0f запросов данных + ~%.0f проверок usage = ~%.0f "
                "запросов в месяц при квоте 200 (Free)",
                cycles_per_month * per_cycle,
                usage_checks,
                cycles_per_month * per_cycle + usage_checks,
            )
            if cycles_per_month * per_cycle + usage_checks > 200:
                log.warning(
                    "расчётный расход квоты выше 200 запросов в месяц - поднимите POLL_INTERVAL_SEC "
                    "или увеличьте USAGE_CHECK_INTERVAL_SEC"
                )
        delay = 1.0
        last_usage_check = 0.0
        while not self._stop.is_set():
            try:
                async with self.provider as provider:
                    delay = 1.0
                    # Проверка квоты - не чаще одного раза за окно: сам /v1/usage
                    # может стоить запрос, поэтому перед каждым REST-запросом его не дёргаем.
                    now = time.time()
                    if now - last_usage_check >= cfg.usage_check_interval_sec:
                        await quota.refresh(provider)
                        last_usage_check = now
                    paused, note = quota.check()
                    if paused:
                        log.warning("%s - опрос пропускается, ждём следующего окна", note)
                        await self.storage.record_health("quota", "warn", detail=quota.state.as_dict())
                        await self._sleep(cfg.poll_interval)
                        continue
                    if daily is not None:
                        paused, note = daily.check()
                        if paused:
                            log.warning("%s - опрос пропускается", note)
                            await self.storage.record_health("quota", "warn", detail=daily.as_dict())
                            await self._sleep(cfg.poll_interval)
                            continue
                    if note:
                        log.info("%s", note)
                    if self.is_otcfeed:
                        preview_symbols, due_symbols = self._select_due_symbols(
                            provider, last_polled, time.time()
                        )
                    else:
                        preview_symbols, due_symbols = [], list(cfg.symbols)
                    for symbol in preview_symbols:
                        # Пара переведена на публичный preview-уровень.
                        await self._poll_preview(provider, symbol)
                    for symbol in due_symbols:
                        if self._symbol_mode(provider, symbol) == MODE_PREVIEW:
                            await self._poll_preview(provider, symbol)
                            last_polled[symbol] = time.time()
                            continue
                        for tf in poll_tfs:
                            if daily is not None:
                                await daily.acquire()
                            try:
                                await self._poll_once(provider, symbol, tf)
                            except OtcfeedDailyLimitError as exc:
                                # Все аккаунты исчерпали дневной лимит (графики
                                # или запросы): переводим пару в preview-режим.
                                log.warning(
                                    "дневной лимит OTCFeed исчерпан (%s) - %s",
                                    exc,
                                    symbol,
                                )
                                await self.storage.record_health(
                                    "quota", "warn", detail={"symbol": symbol, "reason": str(exc)[:200]}
                                )
                                if self._symbol_mode(provider, symbol) == MODE_PREVIEW:
                                    await self._poll_preview(provider, symbol)
                                break
                        last_polled[symbol] = time.time()
                    if self.is_otcfeed:
                        switch_all = getattr(provider, "switch_all_to_preview", None)
                        all_exhausted = getattr(provider, "all_accounts_exhausted", None)
                        if switch_all is not None and all_exhausted is not None:
                            if all_exhausted():
                                switched = switch_all()
                                if switched:
                                    log.warning(
                                        "все ключи OTCFeed исчерпаны до 00:00 UTC - "
                                        "пары переведены в preview: %s",
                                        ", ".join(switched),
                                    )
                    await self._save_account_state()
                    if self.is_otcfeed:
                        await self._save_last_polled(last_polled)
                    await self.storage.record_health("collector", "ok", detail={"mode": "poll"})
                    await self.storage.set_meta("last_poll_ts", str(time.time()))
                    await self.storage.clear_meta("api_suspended_at")
            except OtChartsSuspendedError as exc:
                # Тариф без доступа к API (free tier на паузе или план не активен).
                # Не долбим эндпоинт: ждём час и пробуем снова.
                self.errors += 1
                await self.storage.bump_counter("errors")
                log.warning(
                    "доступ к API закрыт тарифом (%s) - пауза 3600s, данные не обновляются",
                    exc,
                )
                await self.storage.record_health(
                    "collector", "warn", detail={"suspended": True, "reason": str(exc)[:200]}
                )
                await self.storage.set_meta("api_suspended_at", str(time.time()))
                await self._sleep(3600.0)
                continue
            except (OtChartsRateLimitError, OtcfeedRateLimitError) as exc:
                self.errors += 1
                await self.storage.bump_counter("errors")
                wait = exc.retry_after if exc.retry_after is not None else 60.0
                log.warning("rate limited (429), ждём %.0fs: %s", wait, exc)
                await self.storage.record_health("collector", "warn", detail={"retry_after": wait})
                await self._sleep(wait)
                continue
            except (OtChartsError, OtcfeedError, ProviderError) as exc:
                self.errors += 1
                await self.storage.bump_counter("errors")
                delay = min(cfg.backoff_max, delay * 2) + random.uniform(0, 1)
                log.warning("poll error, retry in %.1fs: %s", delay, exc)
                await self._sleep(delay)
                continue
            await self._sleep(cfg.poll_interval)

    def _poll_interval_for(self, symbol: str) -> int:
        """Интервал опроса пары: приоритетные чаще, остальные реже."""
        cfg = self.cfg
        if symbol in set(cfg.poll_priority_symbols()):
            return max(1, int(cfg.otcfeed_priority_interval_sec))
        return max(1, int(cfg.otcfeed_normal_interval_sec))

    def _select_due_symbols(
        self,
        provider,
        last_polled: dict[str, float],
        now: float,
    ) -> tuple[list[str], list[str]]:
        """Пары к опросу в этот такт: (preview, due) для OTCFeed.

        Preview-пары (без ключа) опрашиваются каждый такт, как раньше.
        Ключевые пары - по своему интервалу: приоритетные раз в час,
        остальные раз в 6 часов. Приоритетные идут первыми, внутри группы -
        самые давно опрошенные.
        """
        cfg = self.cfg
        priority = set(cfg.poll_priority_symbols())
        preview: list[str] = []
        due: list[str] = []
        for symbol in cfg.symbols:
            if self._symbol_mode(provider, symbol) == MODE_PREVIEW:
                preview.append(symbol)
                continue
            interval = self._poll_interval_for(symbol)
            last = last_polled.get(symbol, 0.0)
            if now - last >= interval:
                due.append(symbol)
        due.sort(key=lambda s: (0 if s in priority else 1, last_polled.get(s, 0.0)))
        return preview, due

    async def _restore_last_polled(self) -> dict[str, float]:
        """Восстановить время последнего опроса пар из базы (перезапуск)."""
        try:
            raw = await self.storage.get_meta(LAST_POLLED_KEY)
        except Exception:  # pragma: no cover
            return {}
        if not raw:
            return {}
        try:
            import json as _json

            data = _json.loads(raw)
        except (ValueError, TypeError):
            return {}
        if not isinstance(data, dict):
            return {}
        out: dict[str, float] = {}
        for key, value in data.items():
            try:
                out[str(key)] = float(value)
            except (TypeError, ValueError):
                continue
        return out

    async def _save_last_polled(self, last_polled: dict[str, float]) -> None:
        """Сохранить время последнего опроса пар в базу."""
        try:
            import json as _json

            await self.storage.set_meta(LAST_POLLED_KEY, _json.dumps(last_polled))
        except Exception as exc:  # pragma: no cover
            log.warning("не удалось сохранить время опроса OTCFeed: %s", exc)

    async def _restore_account_state(self) -> None:
        """Восстановить счётчики дневных лимитов OTCFeed из базы."""
        provider = self.provider
        restore = getattr(provider, "restore_pool_state", None)
        if restore is None:
            return
        try:
            raw = await self.storage.get_meta(ACCOUNTS_STATE_KEY)
        except Exception:  # pragma: no cover - база может быть недоступна
            return
        if not raw:
            return
        try:
            import json as _json

            data = _json.loads(raw)
        except (ValueError, TypeError):
            return
        if restore(data):
            log.info("восстановлены дневные лимиты OTCFeed из базы")

    async def _save_account_state(self) -> None:
        """Сохранить счётчики дневных лимитов OTCFeed в базу."""
        provider = self.provider
        state = getattr(provider, "pool_state", None)
        if state is None:
            return
        try:
            import json as _json

            await self.storage.set_meta(ACCOUNTS_STATE_KEY, _json.dumps(state()))
        except Exception as exc:  # pragma: no cover - не ломаем сбор из-за базы
            log.warning("не удалось сохранить состояние аккаунтов: %s", exc)

    async def _warmup_history(self) -> None:
        """Прогреть базу историей перед живым потоком.

        На старте база пустая, а индикаторам (EMA200, RSI14, ATR) нужны
        закрытые бары. На Lite живое окно - около 3 дней M1-баров, этого
        хватает, чтобы сразу считать сигналы, а не ждать сутки накопления.
        """
        cfg = self.cfg
        if not cfg.has_api_key:
            return
        base_tf = min(cfg.timeframes) if cfg.timeframes else 60
        try:
            async with self.provider as provider:
                for symbol in cfg.symbols:
                    try:
                        await self._poll_once(provider, symbol, base_tf)
                    except (OtChartsError, OtcfeedError) as exc:
                        log.warning("прогрев истории не удался для %s: %s", symbol, exc)
        except (OtChartsError, OtcfeedError) as exc:
            log.warning("прогрев истории пропущен: %s", exc)
        await self.storage.set_meta("warmed_up_at", str(time.time()))

    def _symbol_mode(self, provider: Provider, symbol: str) -> str:
        """Режим источника для пары ("key" или "preview")."""
        getter = getattr(provider, "mode_of", None)
        if getter is None:
            return MODE_KEY
        try:
            return str(getter(symbol))
        except Exception:  # pragma: no cover - провайдер без пула
            return MODE_KEY

    async def _poll_preview(self, provider: Provider, symbol: str) -> None:
        """Собрать пару с публичного preview-уровня провайдера.

        Preview отдаёт максимум 120 баров за запрос и только базовые
        таймфреймы 1m и 5m. M5 берём у провайдера (120 баров - хватает
        для анализа), M2/M3/M15 агрегируем локально из минутных баров.
        Накопление идёт в SQLite, поэтому со временем баров становится
        достаточно; логика анализа не ослабляется.
        """
        cfg = self.cfg
        preview = getattr(provider, "preview_candles", None)
        if preview is None:
            return
        now = time.time()
        minute_bars: list[dict] = []
        for tf in self.preview_tfs:
            try:
                payload = await preview(symbol, tf=tf, limit=120)
            except (OtcfeedError, ProviderError) as exc:
                log.warning("preview-запрос не удался для %s (tf=%s): %s", symbol, tf, exc)
                continue
            bars = [b for b in (payload.get("candles", []) or []) if b.get("complete", True)]
            if not bars:
                continue
            rows = [
                {
                    "symbol": symbol,
                    "tf": tf,
                    "time": int(bar["time"]),
                    "open": float(bar["open"]),
                    "high": float(bar["high"]),
                    "low": float(bar["low"]),
                    "close": float(bar["close"]),
                    "volume": float(bar.get("volume") or 0.0),
                    "tick_count": 0,
                    "closed": 1,
                    "source": self.preview_source,
                    "received_at": now,
                }
                for bar in bars
            ]
            await self.storage.upsert_candles(rows)
            await self.storage.bump_counter("preview_bars", len(rows))
            if tf == 60:
                minute_bars = bars
        # M2/M3/M15 строим локально из накопленных минутных баров в базе.
        # Минутная история растёт от опроса к опросу, поэтому и число
        # закрытых баров на этих таймфреймах растёт.
        if self.preview_agg.timeframes:
            # Читаем накопленную минутную историю: чем больше её в базе,
            # тем больше закрытых баров на M2/M3/M15 (60 баров - минимум
            # для анализа, он не ослабляется).
            stored = await self.storage.candles(symbol, 60, limit=2000)
            if stored:
                agg = CandleAggregator(list(self.preview_agg.timeframes))
                closed: list[Any] = []
                for ts, price in pseudo_ticks_from_bars(stored):
                    closed.extend(agg.add_tick(symbol, ts, price).closed_candles)
                closed.extend(agg.flush())
                if closed:
                    await self.storage.upsert_candles(
                        [c.as_row(self.preview_own_source, now) for c in closed]
                    )
                    await self.storage.bump_counter("own_candles", len(closed))
        if minute_bars:
            last = minute_bars[-1]
            await self.storage.insert_tick(
                symbol,
                int(last["time"]),
                float(last["close"]),
                received_at=now,
                source=self.preview_tick_source,
            )
            self.tracker.add(now, int(last["time"]))
        await self._report_preview_coverage(symbol)

    async def _report_preview_coverage(self, symbol: str) -> None:
        """Честно сказать, сколько закрытых баров накоплено в preview-режиме.

        Требование анализа - 60 закрытых баров на таймфрейм. Пока их
        меньше, сигнала по этому таймфрейму не будет: это ожидаемо.
        """
        need = max(1, int(getattr(self._signal_cfg, "min_bars", 60) or 60))
        short: list[str] = []
        for tf in sorted(set(int(t) for t in self.cfg.timeframes) | {300, 900}):
            count = len(await self.storage.candles(symbol, tf, limit=500))
            if count < need:
                short.append(f"{tf}s:{count}/{need}")
        if short:
            log.warning(
                "preview %s: недостаточно закрытых баров (%s) - сигнала по этим "
                "таймфреймам пока нет, история копится в базе",
                symbol,
                ", ".join(short),
            )

    async def _poll_once(self, provider: Provider, symbol: str, tf: int) -> None:
        """Один запрос: забираем максимум баров базового ТФ одним запросом."""
        cfg = self.cfg
        try:
            payload = await provider.candles(symbol, tf=tf, limit=cfg.poll_limit)
        except OtChartsPlanError as exc:
            log.warning("запрос с limit=%d отклонён (%s) - повтор с limit=300", cfg.poll_limit, exc)
            payload = await provider.candles(symbol, tf=tf, limit=300)
        now = time.time()
        bars = payload.get("candles", []) or []
        # Формирующийся бар (complete=false у OTCFeed) не сохраняем: он ещё
        # может измениться, а нам нужны только закрытые бары.
        closed_bars = [bar for bar in bars if bar.get("complete", True)]
        rows = []
        for bar in closed_bars:
            rows.append(
                {
                    "symbol": symbol,
                    "tf": tf,
                    "time": int(bar["time"]),
                    "open": float(bar["open"]),
                    "high": float(bar["high"]),
                    "low": float(bar["low"]),
                    "close": float(bar["close"]),
                    "volume": float(bar.get("volume") or 0.0),
                    "tick_count": 0,
                    "closed": 1,
                    "source": self.poll_source,
                    "received_at": now,
                }
            )
        await self.storage.upsert_candles(rows)
        if closed_bars and self.poll_agg.timeframes:
            # rebuild a tick-like series from the polled base bars and aggregate
            # it with our own logic for the remaining timeframes
            for ts, price in pseudo_ticks_from_bars(closed_bars):
                result = self.poll_agg.add_tick(symbol, ts, price)
                if result.closed_candles:
                    await self.storage.upsert_candles(
                        [c.as_row(self.own_source, now) for c in result.closed_candles]
                    )
                    await self.storage.bump_counter("own_candles", len(result.closed_candles))
        if closed_bars:
            last = closed_bars[-1]
            # A REST bar is not a tick. We store the close as a *poll* pseudo-tick
            # so that /price has something to show; source marks it clearly.
            await self.storage.insert_tick(
                symbol, int(last["time"]), float(last["close"]), received_at=now, source=self.tick_source
            )
            await self.storage.bump_counter("poll_bars", len(closed_bars))
            self.tracker.add(now, int(last["time"]))
        gaps = payload.get("gaps", {}) or {}
        if gaps.get("missingBars"):
            await self.storage.bump_counter("api_missing_bars", float(gaps["missingBars"]))
            await self.storage.record_health(
                "gaps", "warn", detail={"symbol": symbol, "tf": tf, **gaps}
            )

    # -- sse mode ---------------------------------------------------------
    async def run_sse(self) -> None:
        cfg = self.cfg
        agg = CandleAggregator(cfg.timeframes)
        quota = QuotaManager(self.storage, cfg.quota_warn_ratio)
        log.info("sse mode: streaming %s from venue %s", cfg.symbols, cfg.venue)
        await self._warmup_history()
        backoff = 1.0
        while not self._stop.is_set():
            try:
                async with OtChartsClient(
                    cfg.api_key, base_url=cfg.base_url, timeout=cfg.request_timeout,
                    stream_timeout=cfg.stream_timeout,
                ) as client:
                    # открытие потока = 1 слот квоты (Lite: 7000/день)
                    quota.note_stream_opened()
                    await self.storage.bump_counter("streams_opened")
                    # выплаты доступны только на платном тарифе
                    try:
                        payouts = await client.fetch_payouts(venue=cfg.venue)
                    except OtChartsError:
                        payouts = {}
                    if payouts:
                        self.payout = payouts.get(cfg.symbols[0]) if cfg.symbols else None
                        log.info("payout по инструментам: %s", payouts)
                    else:
                        self.payout = None
                        log.info("выплаты недоступны на этом тарифе - прибыльность не рассчитана")
                    async for event in client.stream_with_reconnect(
                        cfg.symbols, venue=cfg.venue, on_reconnect=self._on_reconnect
                    ):
                        await self._handle_event(event, agg)
                        backoff = 1.0
            except (OtChartsPlanError, OtChartsSuspendedError) as exc:
                self.errors += 1
                await self.storage.bump_counter("errors")
                log.warning(
                    "live stream refused by the plan (%s). Falling back to REST polling.", exc
                )
                await self.storage.set_meta("api_suspended_at", str(time.time()))
                await self.run_poll()
                return
            except OtChartsRateLimitError as exc:
                self.errors += 1
                wait = exc.retry_after if exc.retry_after is not None else 60.0
                log.warning("stream rate limited, waiting %.0fs", wait)
                await self._sleep(wait)
            except OtChartsError as exc:
                self.errors += 1
                await self.storage.bump_counter("errors")
                backoff = min(cfg.backoff_max, backoff * 2) + random.uniform(0, 1)
                log.warning("stream error, retry in %.1fs: %s", backoff, exc)
                await self._sleep(backoff)

    def _on_reconnect(self, attempt: int, delay: float, error: Exception) -> None:
        self.reconnects += 1
        log.warning("reconnect #%d in %.1fs: %s", attempt, delay, error)

    async def _handle_event(self, event, agg: CandleAggregator) -> None:
        name = event.event
        data = event.data or {}
        now = time.time()
        if name == "connected":
            log.info("stream connected: %s", data.get("symbols"))
            await self.storage.set_meta("stream_symbols", ",".join(data.get("symbols", []) or []))
        elif name == "tick":
            symbol = data.get("symbol")
            price = data.get("price")
            ts = data.get("time")
            if symbol is None or price is None or ts is None:
                return
            t0 = time.perf_counter()
            await self.storage.insert_tick(symbol, int(ts), float(price), received_at=now, source="sse")
            await self.storage.record_latency("tick_db", (time.perf_counter() - t0) * 1000.0)
            await self.storage.bump_counter("ticks")
            self.tracker.add(now, int(ts))
            self.last_tick_ts = int(ts)
            result = agg.add_tick(symbol, int(ts), float(price))
            if result.closed_candles:
                await self.storage.upsert_candles([c.as_row("own_sse", now) for c in result.closed_candles])
                await self.storage.bump_counter("own_candles", len(result.closed_candles))
                # закрытие бара -> немедленный пересчёт индикаторов и проверка сигнала
                await self._evaluate_signal(symbol, source="sse", now=now)
            if result.gaps:
                await self.storage.bump_counter("own_missing_bars", result.gaps)
                await self.storage.record_health("gaps", "warn", detail={"missing": result.gaps})
        elif name == "dropped":
            self.dropped += len(data.get("dropped", []) or [])
            await self.storage.bump_counter("dropped", len(data.get("dropped", []) or []))
            log.warning("stream dropped instruments: %s (%s)", data.get("dropped"), data.get("reason"))
        elif name == "closed":
            log.warning("instrument closed by the broker: %s (%s)", data.get("closed"), data.get("reason"))
            await self.storage.record_health("stream", "warn", detail=data)
        elif name == "replaced":
            log.warning("stream replaced: %s", data.get("reason"))
            await self.storage.record_health("stream", "warn", detail=data)
        await self.storage.record_health("stream", "ok", detail={"event": name})

    # -- сигналы ----------------------------------------------------------
    async def _evaluate_signal(self, symbol: str, source: str, now: float | None = None) -> Signal | None:
        """Пересчитать сигнал по закрытым барам и сохранить его в базу.

        Молчание - основной режим: если фильтры не прошли, сигнал не
        создаётся и ничего не отправляется.
        """
        now = now or time.time()
        cfg = self.cfg
        windows: dict[int, list[dict]] = {}
        for tf in cfg.timeframes:
            bars = await self.storage.candles(symbol, tf, limit=300)
            if bars:
                windows[tf] = bars
        if not windows:
            return None
        engine = SignalEngine(self._signal_cfg)
        result = engine.evaluate(windows, now=now)
        if result.signal is None:
            # тишина: только счётчики, никаких "почти сигналов" в лог-канал
            await self.storage.bump_counter("signals_silent")
            return None
        signal = result.signal
        signal.data_source = source
        if self.last_tick_ts is not None:
            signal.quote_age_ms = max(0.0, (now - self.last_tick_ts) * 1000.0)
        signal.payout = self.payout
        signal_id = await self.storage.save_signal(signal)
        await self.storage.bump_counter("signals")
        latency = max(0.0, (now - signal.entry_ts + cfg.utc_offset) * 1000.0)
        await self.storage.record_latency("bar_signal", latency)
        log.info(
            "сигнал #%d %s %s score=%.1f (%s), задержка закрытие бара->сигнал %.0f мс, "
            "возраст котировки %.0f мс, источник %s",
            signal_id,
            signal.direction,
            signal.pair,
            signal.score,
            signal.strength_label,
            latency,
            signal.quote_age_ms or 0.0,
            source,
        )
        return signal

    # -- main -------------------------------------------------------------
    async def _resolve_mode(self) -> str:
        """Выбрать режим: auto - по плану из /v1/usage, иначе как в конфиге."""
        cfg = self.cfg
        # Режим, выбранный пользователем в Telegram (кнопка «Настройки»),
        # хранится в базе и важнее переменной окружения.
        try:
            stored = await self.storage.get_meta("live_mode")
        except Exception:  # pragma: no cover - база может быть недоступна
            stored = None
        if stored in ("auto", "free", "lite"):
            cfg.live_mode = stored
            log.info("режим из настроек Telegram: %s", stored)

        if cfg.mode == "sse":
            # явный выбор пользователя (MODE=sse) - уважаем
            return "sse"

        if cfg.provider == PROVIDER_OTCFEED:
            # На бесплатном тарифе OTCFeed живого потока нет (/v1/stream
            # закрыт), поэтому работаем только REST-опросом.
            log.info(
                "провайдер OTCFeed: живой поток недоступен на бесплатном тарифе - режим poll "
                "(данные с задержкой %d мин)",
                cfg.data_delay_min,
            )
            await self.storage.set_meta("live_mode", cfg.live_mode)
            return "poll"

        # Узнаём тариф: от него зависит, доступен ли живой поток.
        usage = None
        if cfg.has_api_key:
            try:
                async with OtChartsClient(
                    cfg.api_key, base_url=cfg.base_url, timeout=cfg.request_timeout
                ) as client:
                    usage = await client.fetch_usage()
            except OtChartsSuspendedError as exc:
                # HTTP 402: провайдер закрыл доступ к API по тарифу.
                usage = {"plan": PLAN_FREE}
                log.warning("тариф не даёт доступа к API (%s) - работаем в режиме опроса", exc)
            except OtChartsError as exc:
                log.warning("не удалось получить /v1/usage для выбора режима: %s", exc)

        mode = choose_mode(cfg.live_mode, usage)
        plan = detect_plan(usage)
        log.info(
            "выбран режим: %s (LIVE_MODE=%s, план: %s)",
            mode,
            cfg.live_mode,
            plan or "неизвестен",
        )
        await self.storage.set_meta("live_mode", cfg.live_mode)
        await self.storage.set_meta("usage", str(usage)[:2000] if usage else "")
        return mode

    async def run(self) -> None:
        await self.storage.connect()
        self.cfg.mode = await self._resolve_mode()
        await self.storage.set_meta("started_at", str(self.started_at))
        await self.storage.set_meta("mode", self.cfg.mode)
        await self.storage.set_meta("venue", self.cfg.venue)
        await self.storage.set_meta("provider", self.cfg.provider)
        await self.storage.set_meta("broker", self.cfg.broker)
        await self.storage.set_meta("symbols", ",".join(self.cfg.symbols))
        if self.cfg.offline:
            key_name = (
                "OTCFEED_API_KEY" if self.cfg.provider == PROVIDER_OTCFEED else "OTCHARTS_API_KEY"
            )
            log.warning(
                "%s is not set - there is no live data to collect. "
                "The collector stays idle until a key is provided (see README).",
                key_name,
            )
            await self.storage.record_health("collector", "idle", detail={"reason": "no api key"})
            while not self._stop.is_set():
                await self._sleep(5)
            return
        if self.cfg.mode == "sse":
            self._warn_free_tier()
            await self.run_sse()
        else:
            await self.run_poll()

    async def snapshot(self) -> Any:
        return await build_snapshot(
            self.storage,
            self.cfg,
            self.tracker,
            online=not self._stop.is_set(),
            reconnects=self.reconnects,
            errors=self.errors,
            dropped=self.dropped,
            started_at=self.started_at,
        )


async def run_collector(cfg: Config, storage: Storage | None = None) -> None:
    collector = Collector(cfg, storage)
    await collector.run()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="otcbot.collector")
    parser.add_argument("--no-bot", action="store_true", help="collector only (no Telegram bot)")
    parser.add_argument("--mode", choices=("poll", "sse"), default=None)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    if args.mode:
        cfg.mode = args.mode
    try:
        asyncio.run(run_collector(cfg))
    except KeyboardInterrupt:
        log.info("collector stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
