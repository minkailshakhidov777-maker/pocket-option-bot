"""Self-test command.

Live mode (OTCHARTS_API_KEY set): talks to the real OTCharts API.
Offline mode (no key): talks to a local mock of the documented API and says
so explicitly - it never pretends that live data was received.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .backfill import backfill
from .candles import CandleAggregator, align_bar
from .config import Config, db_path, load_config
from .mock_server import MockOTChartsServer
from .otcharts import OtChartsClient, OtChartsError, OtChartsPlanError
from .storage import Storage

TFS = (60, 120, 180, 300, 900)


@dataclass
class Section:
    name: str
    ok: bool = False
    detail: str = ""
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class SelfTestReport:
    mode: str  # "live" or "offline-mock"
    sections: list[Section] = field(default_factory=list)

    def add(self, section: Section) -> None:
        self.sections.append(section)

    def render(self) -> str:
        lines = [
            "=" * 62,
            f"otcbot selftest - mode: {self.mode}",
            "=" * 62,
        ]
        for s in self.sections:
            mark = "OK  " if s.ok else "FAIL"
            lines.append(f"[{mark}] {s.name}")
            if s.detail:
                lines.append(f"       {s.detail}")
        free = [
            "not available on the free tier (needs API Lite $15/month):",
            "  - SSE live stream /v1/stream",
            "  - history paging with before=",
            "  - payout percentages",
        ]
        lines.append("-" * 62)
        lines.append("Free tier limitations:")
        for item in free:
            lines.append(item)
        lines.append("-" * 62)
        lines.append(f"result: {sum(1 for s in self.sections if s.ok)}/{len(self.sections)} sections passed")
        return "\n".join(lines)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "sections": [{"name": s.name, "ok": s.ok, "detail": s.detail, "data": s.data} for s in self.sections],
        }


def _pseudo_ticks_from_m1(bars: list[dict]) -> list[tuple[int, float]]:
    """Represent every M1 bar by four ticks (open, high, low, close)."""
    ticks: list[tuple[int, float]] = []
    for bar in bars:
        base = int(bar["time"])
        ticks.append((base, float(bar["open"])))
        ticks.append((base + 1, float(bar["high"])))
        ticks.append((base + 2, float(bar["low"])))
        ticks.append((base + 3, float(bar["close"])))
    return ticks


async def _check_api(client: OtChartsClient, report: SelfTestReport) -> None:
    try:
        usage = await client.fetch_usage()
        req = usage.get("requests", {})
        streams = usage.get("streams", {})
        report.add(
            Section(
                "/v1/usage",
                True,
                "plan={plan} requests {used}/{quota} streams {open}/{limit}".format(
                    plan=usage.get("planName") or usage.get("plan"),
                    used=req.get("used"),
                    quota=req.get("quota"),
                    open=streams.get("open"),
                    limit=streams.get("limit"),
                ),
                usage,
            )
        )
    except OtChartsError as exc:
        report.add(Section("/v1/usage", False, str(exc)))

    try:
        venues = await client.fetch_venues()
        otc = next((v for v in venues.get("venues", []) if v.get("id") == "otc"), None)
        report.add(
            Section(
                "/v1/venues",
                bool(otc),
                f"otc venue: {json.dumps(otc) if otc else 'not found'}",
                {"otc": otc},
            )
        )
    except OtChartsError as exc:
        report.add(Section("/v1/venues", False, str(exc)))

    try:
        symbols = await client.fetch_symbols("otc")
        names = [s.get("symbol") for s in symbols.get("symbols", [])]
        report.add(
            Section(
                "/v1/symbols",
                bool(names),
                f"{symbols.get('count', len(names))} symbols, e.g. {names[:5]}",
                {"count": symbols.get("count")},
            )
        )
    except OtChartsError as exc:
        report.add(Section("/v1/symbols", False, str(exc)))


async def _check_candles(client: OtChartsClient, storage: Storage, cfg: Config, report: SelfTestReport) -> dict:
    symbol = cfg.symbols[0]
    bars_by_tf: dict[int, list[dict]] = {}
    for tf in TFS:
        try:
            payload = await client.fetch_candles(symbol, tf=tf, limit=200, venue=cfg.venue)
            bars = payload.get("candles", []) or []
            bars_by_tf[tf] = bars
            await storage.upsert_candles(
                [
                    {
                        "symbol": symbol,
                        "tf": tf,
                        "time": int(b["time"]),
                        "open": float(b["open"]),
                        "high": float(b["high"]),
                        "low": float(b["low"]),
                        "close": float(b["close"]),
                        "volume": float(b.get("volume") or 0),
                        "tick_count": 0,
                        "closed": 1,
                        "source": "otcharts_rest",
                        "received_at": time.time(),
                    }
                    for b in bars
                ]
            )
        except OtChartsError as exc:
            report.add(Section(f"/v1/candles {symbol} tf={tf}", False, str(exc)))
            bars_by_tf[tf] = []
    ok = all(bars_by_tf.get(tf) for tf in TFS)
    report.add(
        Section(
            "candles M1/M2/M3/M5/M15 fetched and stored",
            ok,
            ", ".join(f"tf{tf}={len(bars_by_tf.get(tf, []))}" for tf in TFS),
            {str(tf): len(bars) for tf, bars in bars_by_tf.items()},
        )
    )
    return bars_by_tf


async def _check_aggregation(bars_by_tf: dict[int, list[dict]], report: SelfTestReport) -> None:
    """Compare our own aggregation with the server candles."""
    m1 = bars_by_tf.get(60, [])
    if not m1:
        report.add(Section("own aggregation vs server candles", False, "no M1 bars to compare"))
        return
    ticks = _pseudo_ticks_from_m1(m1)
    detail = []
    all_ok = True
    for tf in (120, 180, 300, 900):
        agg = CandleAggregator([tf])
        own = []
        for ts, price in ticks:
            own.extend(agg.add_tick("EURUSD_otc", ts, price).closed_candles)
        own.extend(agg.flush())
        own_map = {c.time: c for c in own}
        server = bars_by_tf.get(tf, [])
        matched = 0
        compared = 0
        oc_exact = 0
        for bar in server:
            mine = own_map.get(int(bar["time"]))
            if mine is None:
                continue
            compared += 1
            if abs(mine.open - bar["open"]) < 1e-9 and abs(mine.close - bar["close"]) < 1e-9:
                oc_exact += 1
            if (
                abs(mine.high - bar["high"]) < 1e-9
                and abs(mine.low - bar["low"]) < 1e-9
            ):
                matched += 1
        ok = compared > 0 and oc_exact == compared
        all_ok = all_ok and ok
        detail.append(
            f"tf{tf}: compared={compared} open/close exact={oc_exact} full OHLC exact={matched}"
        )
    report.add(
        Section(
            "own aggregation vs server candles (open/close must match exactly)",
            all_ok,
            "; ".join(detail),
        )
    )


async def _check_boundaries(bars_by_tf: dict[int, list[dict]], report: SelfTestReport) -> None:
    problems = []
    for tf, bars in bars_by_tf.items():
        for bar in bars:
            t = int(bar["time"])
            if t % tf != 0:
                problems.append(f"tf{tf} bar {t} not aligned")
                break
            if not (float(bar["low"]) <= float(bar["open"]) <= float(bar["high"])):
                problems.append(f"tf{tf} bar {t} OHLC inconsistent")
                break
            if not (float(bar["low"]) <= float(bar["close"]) <= float(bar["high"])):
                problems.append(f"tf{tf} bar {t} close out of range")
                break
    report.add(
        Section(
            "candle boundaries M1/M2/M3/M5/M15",
            not problems,
            "all bars aligned to timeframe borders and OHLC consistent"
            if not problems
            else "; ".join(problems),
        )
    )


async def _check_stream(client: OtChartsClient, cfg: Config, report: SelfTestReport) -> None:
    """Open the SSE stream briefly and report what happened."""
    ticks = 0
    try:
        async for event in client.stream(cfg.symbols, venue=cfg.venue, max_events=8):
            if event.event == "tick":
                ticks += 1
        report.add(Section("SSE stream /v1/stream", True, f"received {ticks} ticks", {"ticks": ticks}))
    except OtChartsPlanError as exc:
        report.add(
            Section(
                "SSE stream /v1/stream",
                False,
                f"refused by the current plan (expected on Free): {exc}",
            )
        )
    except OtChartsError as exc:
        report.add(Section("SSE stream /v1/stream", False, f"error: {exc}"))


async def _check_reconnect(base_url: str, cfg: Config, report: SelfTestReport) -> None:
    """Mock SSE server drops the connection - the client must reconnect."""
    with MockOTChartsServer(drop_after_ticks=3) as server:
        reconnects = []
        ticks = 0

        def on_reconnect(attempt, delay, error):
            reconnects.append((attempt, delay, str(error)))

        async with OtChartsClient(cfg.api_key, base_url=server.base_url, timeout=10, stream_timeout=10) as client:
            deadline = time.time() + 20
            try:
                async for event in client.stream_with_reconnect(
                    cfg.symbols, venue=cfg.venue, on_reconnect=on_reconnect
                ):
                    if event.event == "tick":
                        ticks += 1
                    if len(reconnects) >= 2 or time.time() > deadline:
                        break
            except asyncio.CancelledError:
                pass
            except OtChartsError as exc:
                report.add(Section("reconnect after a dropped stream", False, f"error: {exc}"))
                return
    ok = len(reconnects) >= 1 and ticks > 3
    report.add(
        Section(
            "reconnect after a dropped stream",
            ok,
            f"reconnects={len(reconnects)}, ticks received after reconnect={ticks}",
            {"reconnects": len(reconnects), "ticks": ticks},
        )
    )


async def _check_persistence(storage: Storage, cfg: Config, report: SelfTestReport) -> None:
    """Data written before a restart must still be readable afterwards."""
    path = db_path(cfg)
    await storage.close()
    async with Storage(path) as reopened:
        counts = await reopened.counts()
        symbol = cfg.symbols[0]
        last = await reopened.last_candle(symbol, 60)
    ok = counts.get("candles", 0) > 0 and last is not None
    report.add(
        Section(
            "history survives a process restart (SQLite)",
            ok,
            f"after reopen: {counts} (last M1 candle time: {last['time'] if last else None})",
            counts,
        )
    )


async def run_selftest(cfg: Config) -> SelfTestReport:
    live = cfg.has_api_key
    report = SelfTestReport(mode="live" if live else "offline-mock (no API key - no live data)")
    storage = Storage(db_path(cfg))
    await storage.connect()

    if live:
        base_url = cfg.base_url
        server = None
    else:
        server = MockOTChartsServer()
        server.start()
        base_url = server.base_url

    try:
        async with OtChartsClient(cfg.api_key, base_url=base_url, timeout=cfg.request_timeout) as client:
            await _check_api(client, report)
            bars_by_tf = await _check_candles(client, storage, cfg, report)
            await _check_aggregation(bars_by_tf, report)
            await _check_boundaries(bars_by_tf, report)
            await _check_stream(client, cfg, report)
        await _check_reconnect(base_url, cfg, report)
        await _check_persistence(storage, cfg, report)
    finally:
        if server is not None:
            server.stop()
        await storage.close()
    return report


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="otcbot.selftest")
    parser.add_argument("--json", action="store_true", help="also write reports/selftest.json")
    args = parser.parse_args(argv)
    cfg = load_config()
    report = asyncio.run(run_selftest(cfg))
    print(report.render())
    if args.json:
        out = Path("reports/selftest.json")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report.as_dict(), indent=2, ensure_ascii=False, default=str))
        print(f"report written to {out}")
    return 0 if all(s.ok for s in report.sections if s.name != "SSE stream /v1/stream") else 1


if __name__ == "__main__":
    raise SystemExit(main())
