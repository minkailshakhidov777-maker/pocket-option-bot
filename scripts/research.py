"""Исследовательский харнесс: быстрый прогон сигнального ядра по реальным данным.

Использует ТОТ ЖЕ production-движок (otcbot.signals.SignalEngine), но
индикаторы считаются один раз на весь ряд баров (все функции индикаторов
префикс-устойчивы), поэтому прогон 3-дневной истории занимает секунды, а не
минуты.

    PYTHONPATH=. python scripts/research.py --db data/calib2.sqlite3 \
        --symbol po.EURUSD_otc --base-tf 60 --expiry 3
"""

from __future__ import annotations

import argparse
import math
import sqlite3
import statistics
from bisect import bisect_right
from collections import defaultdict

from otcbot import indicators as ind
from otcbot.signals import BLOCK_WEIGHTS, SignalConfig, SignalEngine, compute_score

TF_LIST = (60, 120, 180, 300, 900)


def load(db: str, symbol: str, tfs=TF_LIST) -> dict[int, list[dict]]:
    conn = sqlite3.connect(db)
    out: dict[int, list[dict]] = {}
    for tf in tfs:
        rows = conn.execute(
            "SELECT time, open, high, low, close, closed FROM candles "
            "WHERE symbol=? AND tf=? ORDER BY time",
            (symbol, tf),
        ).fetchall()
        out[tf] = [
            {
                "time": r[0],
                "open": r[1],
                "high": r[2],
                "low": r[3],
                "close": r[4],
                "closed": r[5],
            }
            for r in rows
        ]
    conn.close()
    return out


class CachedIndicators:
    """Кэш полно-рядных значений индикаторов (префикс-устойчивые функции)."""

    def __init__(self, candles: dict[int, list[dict]]) -> None:
        self.full: dict[int, dict] = {}
        self.index: dict[tuple, list[tuple[int, dict]]] = defaultdict(list)
        for tf, bars in candles.items():
            closes = [float(c["close"]) for c in bars]
            highs = [float(c["high"]) for c in bars]
            lows = [float(c["low"]) for c in bars]
            entry = {
                "closes": closes,
                "ema9": ind.ema(closes, 9),
                "ema21": ind.ema(closes, 21),
                "ema50": ind.ema(closes, 50),
                "ema200": ind.ema(closes, 200),
                "rsi": ind.rsi(closes, 14),
                "macd": ind.macd(closes),
                "stoch": ind.stochastic(highs, lows, closes, 14, 3),
                "atr": ind.atr(highs, lows, closes, 14),
                "bb": ind.bollinger(closes, 20, 2.0),
            }
            self.full[tf] = entry
            for idx, last in enumerate(closes):
                self.index[(closes[0], last)].append((tf, entry))

    def _entry(self, closes: list[float]) -> dict | None:
        key = (closes[0], closes[-1])
        for tf, entry in self.index.get(key, []):
            full = entry["closes"]
            if len(full) >= len(closes) and full[len(closes) - 1] == closes[-1]:
                return entry
        return None


def patch(cache: CachedIndicators) -> None:
    """Подменяем функции otcbot.indicators на кэшированные."""
    orig = {
        "ema": ind.ema,
        "rsi": ind.rsi,
        "macd": ind.macd,
        "bollinger": ind.bollinger,
        "stochastic": ind.stochastic,
        "atr": ind.atr,
    }

    def ema(values, period):
        entry = cache._entry(list(values))
        if entry is None:
            return orig['ema'](values, period)
        return entry[f"ema{period}"][: len(values)]

    def rsi(values, period=14):
        entry = cache._entry(list(values))
        if entry is None:
            return orig['rsi'](values, period)
        return entry["rsi"][: len(values)]

    def macd(values, fast=12, slow=26, signal=9):
        entry = cache._entry(list(values))
        if entry is None:
            return orig['macd'](values)
        return entry["macd"][: len(values)]

    def bollinger(values, period=20, mult=2.0):
        entry = cache._entry(list(values))
        if entry is None:
            return orig['bollinger'](values, period, mult)
        return entry["bb"][: len(values)]

    def stochastic(highs, lows, closes, k=14, d=3):
        entry = cache._entry(list(closes))
        if entry is None:
            return orig['stochastic'](highs, lows, closes, k, d)
        return entry["stoch"][: len(closes)]

    def atr(highs, lows, closes, period=14):
        entry = cache._entry(list(closes))
        if entry is None:
            return orig['atr'](highs, lows, closes, period)
        return entry["atr"][: len(closes)]

    ind.ema = ema
    ind.rsi = rsi
    ind.macd = macd
    ind.bollinger = bollinger
    ind.stochastic = stochastic
    ind.atr = atr


def collect(
    candles: dict[int, list[dict]],
    base_tf: int,
    expiry_bars: int,
    min_block: float = 0.05,
    eps: float = 1e-9,
) -> list[dict]:
    """Собирает по каждому бару: вклады блоков, фильтры, исход сделки."""
    cfg = SignalConfig(
        base_tf=base_tf,
        timeframes=TF_LIST,
        min_score=0.0,
        min_confirmations=0,
        poll_interval_sec=10**9,
    )
    engine = SignalEngine(cfg)
    base = candles[base_tf]
    times = {tf: [int(b["time"]) for b in bars] for tf, bars in candles.items()}
    out: list[dict] = []
    for i in range(59, len(base) - expiry_bars):
        entry_ts = int(base[i]["time"]) + base_tf
        windows = {
            tf: bars[: bisect_right(times[tf], entry_ts - tf)]
            for tf, bars in candles.items()
        }
        blocks, details = engine._blocks(windows, base=windows[base_tf], now=entry_ts + 1.0)
        bull = sum(
            BLOCK_WEIGHTS.get(k, 0) * abs(b.bias) * b.strength
            for k, b in blocks.items()
            if b.bias > 0
        )
        bear = sum(
            BLOCK_WEIGHTS.get(k, 0) * abs(b.bias) * b.strength
            for k, b in blocks.items()
            if b.bias < 0
        )
        sign = 1.0 if bull > bear else -1.0
        e: dict[str, float] = {}
        quality = blocks["quality"].strength if "quality" in blocks else 1.0
        breakdown = compute_score(blocks, sign, quality=quality, cfg=cfg)
        e = breakdown.contributions
        W = breakdown.coverage
        raw = breakdown.alignment
        exit_price = float(base[i + expiry_bars]["close"])
        entry_price = float(base[i]["close"])
        out.append(
            {
                "i": i,
                "entry_ts": entry_ts,
                "e": e,
                "score": breakdown.score,
                "W": W,
                "raw": raw,
                "quality": quality,
                "sign": sign,
                "up": exit_price > entry_price,
                "flat": exit_price == entry_price,
                "silence": list(details.get("silence", [])),
                "atr": details.get("atr"),
                "atr_median": details.get("atr_median"),
                "bb_rank": details.get("bb_width_rank"),
                "price": entry_price,
                "blocks": {k: (b.bias, b.strength) for k, b in blocks.items()},
            }
        )
    return out


def score_of(rec: dict) -> float:
    return rec["score"]


def stats(vals: list[bool]) -> dict:
    n = len(vals)
    if not n:
        return {"n": 0, "winrate": None}
    wins = sum(1 for v in vals if v)
    return {"n": n, "winrate": wins / n, "wins": wins}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/calib2.sqlite3")
    ap.add_argument("--symbol", default="po.EURUSD_otc")
    ap.add_argument("--base-tf", type=int, default=60)
    ap.add_argument("--expiry", type=int, default=3)
    args = ap.parse_args()

    candles = load(args.db, args.symbol)
    cache = CachedIndicators(candles)
    patch(cache)
    recs = collect(candles, args.base_tf, args.expiry)
    print(f"баров: {len(recs)}")

    scores = [score_of(r) for r in recs]
    print(
        "score: mean={:.1f} p50={:.1f} p90={:.1f} p99={:.1f} max={:.1f}".format(
            statistics.mean(scores),
            statistics.median(scores),
            sorted(scores)[int(len(scores) * 0.9)],
            sorted(scores)[int(len(scores) * 0.99)],
            max(scores),
        )
    )
    print(
        "raw: mean={:.3f} p90={:.3f} max={:.3f} | W: mean={:.3f} p90={:.3f}".format(
            statistics.mean(r["raw"] for r in recs),
            sorted(r["raw"] for r in recs)[int(len(recs) * 0.9)],
            max(r["raw"] for r in recs),
            statistics.mean(r["W"] for r in recs),
            sorted(r["W"] for r in recs)[int(len(recs) * 0.9)],
        )
    )
    # winrate по бакетам
    for lo, hi, label in ((90, 100, "90+"), (80, 89, "80-89"), (70, 79, "70-79"),
                          (60, 69, "60-69"), (0, 59, "<60")):
        sel = [r for r, s in zip(recs, scores) if lo <= s <= hi and not r["flat"]]
        print(f"  {label:6s} {stats([r['up'] for r in sel])}")
    # влияние фильтров
    filt = defaultdict(list)
    for r, s in zip(recs, scores):
        for reason in r["silence"]:
            key = reason.split(":")[0].split("(")[0].strip()[:40]
            filt[key].append(r["up"])
        if not r["silence"]:
            filt["(без фильтров)"].append(r["up"])
    print("\nфильтры (winrate оставшихся баров):")
    for k, v in sorted(filt.items(), key=lambda kv: -len(kv[1])):
        st = stats(v)
        print(f"  {k:30s} n={st['n']:5d} winrate={st['winrate']}")


if __name__ == "__main__":
    main()
