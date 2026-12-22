"""Command line interface.

    python -m otcbot.cli collector      # collect quotes into SQLite
    python -m otcbot.cli bot            # Telegram bot (long polling)
    python -m otcbot.cli selftest       # self-check (live with a key, mock without)
    python -m otcbot.cli backfill       # load history through /v1/candles
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time

from .backfill import backfill, backfill_provider
from .backtest import BacktestParams, run_backtest_from_db
from .collector import Collector
from .config import PROVIDER_OTCFEED, db_path, load_config, signal_overrides
from .otcharts import OtChartsClient, OtChartsError
from .providers import build_provider
from .payout import NO_PAYOUT_TEXT, breakeven_winrate
from .preflight import run_preflight_async
from .signals import SignalConfig, SignalEngine
from .storage import Storage
from .telegram_app import run_bot, run_dry


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # httpx logs full request URLs at INFO; the Telegram token lives in such a URL.
    logging.getLogger("httpx").setLevel(logging.WARNING)


async def cmd_collector(args: argparse.Namespace) -> int:
    cfg = load_config()
    if args.mode:
        cfg.mode = args.mode
    if args.symbol:
        cfg.symbols = [s.strip() for s in args.symbol.split(",") if s.strip()]
    collector = Collector(cfg)
    if cfg.mode == "sse":
        logging.warning(
            "SSE mode requires the paid API Lite plan ($15/month). On the free tier OTCharts "
            "refuses /v1/stream and the collector falls back to REST polling."
        )
    if cfg.offline:
        key_name = "OTCFEED_API_KEY" if cfg.provider == PROVIDER_OTCFEED else "OTCHARTS_API_KEY"
        logging.warning("%s is not set - the collector will run in offline/dry mode.", key_name)
    try:
        await collector.run()
    except KeyboardInterrupt:
        logging.info("collector stopped")
    return 0


async def cmd_bot(args: argparse.Namespace) -> int:
    cfg = load_config()
    if not cfg.telegram_token:
        logging.warning("TELEGRAM_BOT_TOKEN is not set - running the bot in dry-run mode (stdout).")
        await run_dry(cfg)
        return 0
    await run_bot(cfg)
    return 0


async def cmd_selftest(args: argparse.Namespace) -> int:
    from .selftest import run_selftest

    cfg = load_config()
    report = await run_selftest(cfg)
    print(report.render())
    if args.json:
        import json
        from pathlib import Path

        out = Path("reports/selftest.json")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report.as_dict(), indent=2, ensure_ascii=False, default=str))
        print(f"report written to {out}")
    failed = [s for s in report.sections if not s.ok and s.name != "SSE stream /v1/stream"]
    return 1 if failed else 0


async def _supervised_bot(cfg, dry: bool) -> None:
    """Telegram-часть с перезапуском при падении."""
    while True:
        try:
            if dry:
                await run_dry(cfg)
                return
            await run_bot(cfg)
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - сетевые сбои Telegram
            logging.warning("Telegram-часть упала (%s), перезапуск через 5 с", exc)
            await asyncio.sleep(5)


async def cmd_run(args: argparse.Namespace) -> int:
    """Collector and Telegram bot in one process - one Railway service.

    Сбор данных и бот работают параллельно: падение Telegram-части не
    останавливает сбор (и наоборот), каждая часть перезапускается.
    """
    cfg = load_config()
    collector = Collector(cfg)
    if not cfg.telegram_token:
        logging.warning("TELEGRAM_BOT_TOKEN is not set - the Telegram part stays in dry-run mode.")
    bot_task = asyncio.create_task(_supervised_bot(cfg, dry=not cfg.telegram_token))
    collector_task = asyncio.create_task(collector.run())
    try:
        while True:
            done, pending = await asyncio.wait(
                {bot_task, collector_task}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                exc = task.exception()
                if exc is not None:
                    logging.warning("задача упала: %s", exc)
                    if task is collector_task:
                        collector_task = asyncio.create_task(collector.run())
                    else:
                        bot_task = asyncio.create_task(
                            _supervised_bot(cfg, dry=not cfg.telegram_token)
                        )
                else:
                    # Задача завершилась штатно - сбор не должен останавливаться.
                    if task is collector_task:
                        logging.warning("сбор завершился, перезапускаем")
                        collector_task = asyncio.create_task(collector.run())
                    else:
                        logging.warning("Telegram-часть завершилась, перезапускаем")
                        bot_task = asyncio.create_task(
                            _supervised_bot(cfg, dry=not cfg.telegram_token)
                        )
    except asyncio.CancelledError:
        raise
    finally:
        for task in (bot_task, collector_task):
            task.cancel()
        await asyncio.gather(bot_task, collector_task, return_exceptions=True)


async def cmd_preflight(args: argparse.Namespace) -> int:
    report = await run_preflight_async()
    print(report.render())
    return 0 if report.ok else 1


async def cmd_backfill(args: argparse.Namespace) -> int:
    cfg = load_config()
    symbol = args.symbol or cfg.symbols[0]
    storage = Storage(db_path(cfg))
    await storage.connect()
    try:
        if cfg.provider == PROVIDER_OTCFEED:
            provider = build_provider(cfg)
            async with provider:
                for tf in [int(t) for t in args.tf.split(",") if t.strip()]:
                    result = await backfill_provider(
                        provider,
                        storage,
                        symbol=symbol,
                        tf=tf,
                        limit=min(args.limit, 5000),
                        max_pages=args.pages,
                        source="otcfeed_poll",
                    )
                    print(result.as_dict())
        else:
            async with OtChartsClient(
                cfg.api_key, base_url=cfg.base_url, timeout=cfg.request_timeout
            ) as client:
                for tf in [int(t) for t in args.tf.split(",") if t.strip()]:
                    result = await backfill(
                        client,
                        storage,
                        symbol=symbol,
                        tf=tf,
                        venue=cfg.venue,
                        limit=args.limit,
                        max_pages=args.pages,
                        allow_paging=not args.no_paging,
                    )
                    print(result.as_dict())
    except OtChartsError as exc:
        print(f"error: {exc}")
        return 1
    finally:
        await storage.close()
    return 0


async def cmd_analyze(args: argparse.Namespace) -> int:
    """Текущий вердикт сигнального ядра по данным из базы."""
    cfg = load_config()
    symbol = args.pair or (cfg.symbols[0] if cfg.symbols else "EURUSD_otc")
    storage = Storage(db_path(cfg))
    await storage.connect()
    try:
        windows: dict[int, list[dict]] = {}
        for tf in cfg.timeframes:
            bars = await storage.candles(symbol, tf, limit=300)
            if bars:
                windows[tf] = bars
        if not windows:
            print("данных нет: в базе нет свечей по инструменту " + symbol)
            print("сначала соберите историю: python -m otcbot.cli collector")
            return 0
        sig_cfg = SignalConfig(
            pair=symbol,
            base_tf=args.tf,
            timeframes=tuple(cfg.timeframes),
            min_score=cfg.min_score,
            min_confirmations=cfg.min_confirmations,
            expiry_bars=cfg.expiry_bars,
            poll_interval_sec=cfg.poll_interval_sec,
            **signal_overrides(cfg),
        )
        engine = SignalEngine(sig_cfg)
        result = engine.evaluate(windows, now=time.time())
        latency = await storage.latency_stats("bar_signal")
        print(f"== анализ {symbol} (базовый ТФ {args.tf}) ==")
        for tf, bars in sorted(windows.items()):
            last = bars[-1]
            age = time.time() - (int(last["time"]) + tf - cfg.utc_offset)
            print(f"  ТФ {tf}: баров {len(bars)}, последний бар {last['time']}, возраст данных {age / 60:.0f} мин")
        print(f"  задержка закрытие бара -> сигнал: {latency['avg_ms'] or 0:.0f} мс (последнее: {latency['last_ms'] or 0:.0f} мс)")
        if result.signal is None:
            print("  вердикт: МОЛЧИМ")
            for reason in result.silence_reasons:
                print(f"    - {reason}")
            return 0
        signal = result.signal
        print(f"  вердикт: СИГНАЛ {signal.direction} {signal.pair}, score {signal.score:.1f} ({signal.strength_label})")
        print(f"    вход (закрытие бара) ts={signal.entry_ts}, истечение ts={signal.expiry_ts}")
        print(f"    источник данных: {signal.data_source}, возраст данных: {signal.data_age_sec:.0f} с")
        print("    подтверждения: " + ", ".join(signal.confirmations))
        print("    причины: " + ", ".join(signal.reasons))
        print("    блоки: " + ", ".join(f"{k}={v:.2f}" for k, v in sorted(signal.components.items())))
        print("    score - технический балл соответствия, НЕ вероятность выигрыша")
        if signal.payout is None:
            print("    payout: " + NO_PAYOUT_TEXT)
        else:
            breakeven = breakeven_winrate(signal.payout)
            print(f"    payout: {signal.payout:.0f}%, безубыточная доля выигрышей {breakeven * 100:.1f}%")
        return 0
    finally:
        await storage.close()


async def cmd_backtest(args: argparse.Namespace) -> int:
    """Бэктест по накопленной истории."""
    cfg = load_config()
    symbol = args.pair or (cfg.symbols[0] if cfg.symbols else "EURUSD_otc")
    storage = Storage(db_path(cfg))
    await storage.connect()
    try:
        tfs = [int(t) for t in args.tf.split(",") if t.strip()] or list(cfg.timeframes)
        print(f"== бэктест {symbol} по ТФ {tfs} ==")
        for tf in tfs:
            params = BacktestParams(
                pair=symbol,
                base_tf=tf,
                expiry_bars=args.expiry,
                days=args.days,
                min_score=cfg.min_score,
                min_confirmations=cfg.min_confirmations,
                timeframes=tuple(cfg.timeframes),
            )
            result = await run_backtest_from_db(storage, params)
            summary = result.summary
            print(f"-- базовый ТФ {tf} с. ({params.expiry_bars} бара(ов) экспозиции) --")
            for note in result.notes:
                print(f"   {note}")
            if not summary.get("signals"):
                print("   сигналов нет")
                continue
            print(
                f"   сигналов: {summary['signals']}, побед: {summary['wins']}, "
                f"проигрышей: {summary['losses']}"
            )
            winrate = summary.get("winrate")
            print(f"   winrate: {winrate * 100:.1f}%" if winrate is not None else "   winrate: -")
            pf = summary.get("profit_factor")
            print(f"   profit factor: {pf:.2f}" if pf not in (None, float("inf")) else "   profit factor: -")
            exp = summary.get("expectancy")
            print(f"   expectancy (ед./сигнал): {exp:+.3f}" if exp is not None else "   expectancy: -")
            print(f"   max drawdown (ед.): {summary.get('max_drawdown', 0):.2f}")
            print("   калибровка (бакет score -> фактический winrate):")
            for row in result.calibration:
                if row["winrate"] is None:
                    print(f"     {row['bucket']:>6}: {row['note']} (сигналов {row['signals']})")
                else:
                    print(f"     {row['bucket']:>6}: {row['winrate'] * 100:.1f}% на {row['signals']} сигналах")
            wf = result.walk_forward
            if "learned_threshold" in wf:
                print(
                    f"   walk-forward: порог {wf['learned_threshold']}, "
                    f"in-sample {wf['in_sample']['signals']} сигналов, "
                    f"out-of-sample {wf['out_of_sample']['signals']} сигналов, "
                    f"out-of-sample winrate "
                    + (
                        f"{wf['out_of_sample']['winrate'] * 100:.1f}%"
                        if wf["out_of_sample"]["winrate"] is not None
                        else "-"
                    )
                )
            else:
                print(f"   walk-forward: {wf.get('note')}")
            await storage.save_backtest_run(params.as_dict(), {k: v for k, v in summary.items() if k != "skip_reasons"})
        return 0
    finally:
        await storage.close()


async def cmd_stats(args: argparse.Namespace) -> int:
    """Статистика сигналов из базы."""
    cfg = load_config()
    storage = Storage(db_path(cfg))
    await storage.connect()
    try:
        stats = await storage.stats_over(days=args.days)
        total = stats["total"]
        print(f"== статистика сигналов за {args.days} дней ==")
        if not total["signals"]:
            print("данных нет: сигналов в базе нет")
            return 0
        print(f"  всего сигналов: {total['signals']}, с исходом: {total['resolved']}, без исхода: {total['pending']}")
        print(f"  побед: {total['wins']}, проигрышей: {total['losses']}")
        if total["winrate"] is not None:
            print(f"  winrate: {total['winrate'] * 100:.1f}%")
        pf = total["profit_factor"]
        if pf not in (None, float("inf")):
            print(f"  profit factor: {pf:.2f}")
        exp = total["expectancy"]
        if exp is not None:
            print(f"  expectancy (ед./сигнал): {exp:+.3f}")
        prof = stats["profitability"]
        print(f"  прибыльность: {prof['note']}")
        if prof.get("breakeven_winrate") is not None:
            print(f"  безубыточная доля выигрышей: {prof['breakeven_winrate'] * 100:.1f}%")
        for name, group in (
            ("по парам", stats["by_pair"]),
            ("по ТФ", stats["by_timeframe"]),
            ("по направлению", stats["by_direction"]),
            ("по дням", stats["by_day"]),
        ):
            if not group:
                continue
            print(f"  {name}:")
            for key, row in group.items():
                wr = row["winrate"]
                wr_txt = f"{wr * 100:.1f}%" if wr is not None else "-"
                print(f"    {key}: сигналов {row['signals']}, winrate {wr_txt}")
        return 0
    finally:
        await storage.close()


async def cmd_signals(args: argparse.Namespace) -> int:
    """История сигналов с исходами."""
    cfg = load_config()
    symbol = args.pair or None
    storage = Storage(db_path(cfg))
    await storage.connect()
    try:
        rows = await storage.list_signals(limit=args.limit, pair=symbol, tf=args.tf)
        if not rows:
            print("данных нет: сигналов в базе нет")
            return 0
        print(f"== последние {len(rows)} сигналов ==")
        for row in rows:
            outcome = row.get("outcome") or "ожидает исхода"
            print(
                f"  #{row['id']} {row['pair']} {row['direction']} score={row['score']:.1f} "
                f"({row['strength_label']}) ТФ={row['timeframe']} источник={row.get('data_source', 'poll')} "
                f"исход={outcome} задержка={row.get('latency_ms') or 0:.0f} мс"
            )
        return 0
    finally:
        await storage.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="otcbot")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("collector", help="collect quotes into SQLite")
    p.add_argument("--mode", choices=("poll", "sse"), default=None)
    p.add_argument("--symbol", default=None, help="comma separated symbols")
    p.add_argument("--no-bot", action="store_true")

    p = sub.add_parser("bot", help="run the Telegram bot")
    p.add_argument("--dry-run", action="store_true")

    p = sub.add_parser("selftest", help="self-check against the API or the mock")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("run", help="collector + Telegram bot in one process")

    p = sub.add_parser("preflight", help="check that the secrets are present and work")

    p = sub.add_parser("backfill", help="load history through /v1/candles")
    p.add_argument("--symbol", default=None)
    p.add_argument("--tf", default="60,120,180,300,900")
    p.add_argument("--limit", type=int, default=300)
    p.add_argument("--pages", type=int, default=5)
    p.add_argument("--no-paging", action="store_true", help="do not use before= (free tier)")

    p = sub.add_parser("analyze", help="current signal verdict from the database")
    p.add_argument("--pair", default=None)
    p.add_argument("--tf", type=int, default=300, help="base timeframe in seconds (300 = M5)")

    p = sub.add_parser("backtest", help="backtest over the accumulated history")
    p.add_argument("--pair", default=None)
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--tf", default="60,120,180,300,900", help="comma separated base timeframes")
    p.add_argument("--expiry", type=int, default=3, help="exposure in bars")

    p = sub.add_parser("stats", help="signal statistics from the database")
    p.add_argument("--days", type=int, default=30)

    p = sub.add_parser("signals", help="signal history with outcomes")
    p.add_argument("--pair", default=None)
    p.add_argument("--tf", type=int, default=None)
    p.add_argument("--limit", type=int, default=20)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _setup_logging(args.verbose)
    if args.command == "collector":
        return asyncio.run(cmd_collector(args))
    if args.command == "bot":
        return asyncio.run(cmd_bot(args))
    if args.command == "selftest":
        return asyncio.run(cmd_selftest(args))
    if args.command == "run":
        return asyncio.run(cmd_run(args))
    if args.command == "preflight":
        return asyncio.run(cmd_preflight(args))
    if args.command == "backfill":
        return asyncio.run(cmd_backfill(args))
    if args.command == "analyze":
        return asyncio.run(cmd_analyze(args))
    if args.command == "backtest":
        return asyncio.run(cmd_backtest(args))
    if args.command == "stats":
        return asyncio.run(cmd_stats(args))
    if args.command == "signals":
        return asyncio.run(cmd_signals(args))
    return 2


if __name__ == "__main__":
    sys.exit(main())
