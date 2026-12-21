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

from .backfill import backfill
from .candles import CandleAggregator, pseudo_ticks_from_bars
from .config import Config, db_path, load_config
from .live import PLAN_FREE, choose_mode, detect_plan, describe_mode
from .quality import DelayTracker, build_snapshot
from .quota import QuotaManager
from .signals import Signal, SignalConfig, SignalEngine
from .otcharts import (
    OtChartsClient,
    OtChartsError,
    OtChartsPlanError,
    OtChartsRateLimitError,
    OtChartsSuspendedError,
)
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
            poll_interval_sec=cfg.poll_interval_sec,
        )
        poll_tfs = cfg.poll_timeframes or [min(cfg.timeframes)]
        self.poll_agg = CandleAggregator([tf for tf in cfg.timeframes if tf not in poll_tfs])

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
        # Расход квоты: 1 запрос на цикл (M1) + редкая проверка /v1/usage.
        cycles_per_month = 30 * 86400 / max(1, cfg.poll_interval_sec)
        usage_checks = 30 * 86400 / max(1, cfg.usage_check_interval_sec)
        per_cycle = len(poll_tfs) * len(cfg.symbols)
        log.info(
            "poll mode: %d symbol(s), базовый ТФ %s, интервал %ds, %d запрос(ов) на цикл, "
            "проверка квоты раз в %ds -> ~%.0f запросов данных + ~%.0f проверок usage = ~%.0f "
            "запросов в месяц при квоте 200 (Free)",
            len(cfg.symbols),
            poll_tfs,
            cfg.poll_interval_sec,
            per_cycle,
            cfg.usage_check_interval_sec,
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
                async with OtChartsClient(
                    cfg.api_key, base_url=cfg.base_url, timeout=cfg.request_timeout
                ) as client:
                    delay = 1.0
                    # Проверка квоты - не чаще одного раза за окно: сам /v1/usage
                    # может стоить запрос, поэтому перед каждым REST-запросом его не дёргаем.
                    now = time.time()
                    if now - last_usage_check >= cfg.usage_check_interval_sec:
                        await quota.refresh(client)
                        last_usage_check = now
                    paused, note = quota.check()
                    if paused:
                        log.warning("%s - опрос пропускается, ждём следующего окна", note)
                        await self.storage.record_health("quota", "warn", detail=quota.state.as_dict())
                        await self._sleep(cfg.poll_interval_sec)
                        continue
                    if note:
                        log.info("%s", note)
                    for symbol in cfg.symbols:
                        for tf in poll_tfs:
                            await self._poll_once(client, symbol, tf)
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
            except OtChartsRateLimitError as exc:
                self.errors += 1
                await self.storage.bump_counter("errors")
                wait = exc.retry_after if exc.retry_after is not None else 60.0
                log.warning("rate limited (429), ждём %.0fs: %s", wait, exc)
                await self.storage.record_health("collector", "warn", detail={"retry_after": wait})
                await self._sleep(wait)
                continue
            except OtChartsError as exc:
                self.errors += 1
                await self.storage.bump_counter("errors")
                delay = min(cfg.backoff_max, delay * 2) + random.uniform(0, 1)
                log.warning("poll error, retry in %.1fs: %s", delay, exc)
                await self._sleep(delay)
                continue
            await self._sleep(cfg.poll_interval_sec)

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
            async with OtChartsClient(
                cfg.api_key, base_url=cfg.base_url, timeout=cfg.request_timeout
            ) as client:
                for symbol in cfg.symbols:
                    try:
                        await self._poll_once(client, symbol, base_tf)
                    except OtChartsError as exc:
                        log.warning("прогрев истории не удался для %s: %s", symbol, exc)
        except OtChartsError as exc:
            log.warning("прогрев истории пропущен: %s", exc)
        await self.storage.set_meta("warmed_up_at", str(time.time()))

    async def _poll_once(self, client: OtChartsClient, symbol: str, tf: int) -> None:
        """Один запрос: забираем максимум баров базового ТФ одним запросом."""
        cfg = self.cfg
        try:
            payload = await client.fetch_candles(
                symbol, tf=tf, limit=cfg.poll_limit, venue=cfg.venue
            )
        except OtChartsPlanError as exc:
            log.warning("запрос с limit=%d отклонён (%s) - повтор с limit=300", cfg.poll_limit, exc)
            payload = await client.fetch_candles(symbol, tf=tf, limit=300, venue=cfg.venue)
        now = time.time()
        bars = payload.get("candles", []) or []
        rows = []
        for bar in bars:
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
                    "source": "otcharts_rest",
                    "received_at": now,
                }
            )
        await self.storage.upsert_candles(rows)
        if bars and self.poll_agg.timeframes:
            # rebuild a tick-like series from the polled base bars and aggregate
            # it with our own logic for the remaining timeframes
            for ts, price in pseudo_ticks_from_bars(bars):
                result = self.poll_agg.add_tick(symbol, ts, price)
                if result.closed_candles:
                    await self.storage.upsert_candles(
                        [c.as_row("own_poll", now) for c in result.closed_candles]
                    )
                    await self.storage.bump_counter("own_candles", len(result.closed_candles))
        if bars:
            last = bars[-1]
            # A REST bar is not a tick. We store the close as a *poll* pseudo-tick
            # so that /price has something to show; source marks it clearly.
            await self.storage.insert_tick(
                symbol, int(last["time"]), float(last["close"]), received_at=now, source="poll_rest"
            )
            await self.storage.bump_counter("poll_bars", len(bars))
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
        await self.storage.set_meta("symbols", ",".join(self.cfg.symbols))
        if self.cfg.offline:
            log.warning(
                "OTCHARTS_API_KEY is not set - there is no live data to collect. "
                "The collector stays idle until a key is provided (see README)."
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
