"""Диагностика вклада блоков оценки на реальных данных OTCFeed.

python scripts/analyze_blocks.py --db data/calib2.sqlite3 --symbol po.EURUSD_otc
"""

from __future__ import annotations

import argparse
import sqlite3
import statistics
from collections import defaultdict

from otcbot.signals import BLOCK_WEIGHTS, SignalConfig, SignalEngine


def load(db: str, symbol: str, tfs=(60, 120, 180, 300, 900)) -> dict[int, list[dict]]:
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


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/calib2.sqlite3")
    ap.add_argument("--symbol", default="po.EURUSD_otc")
    ap.add_argument("--base-tf", type=int, default=60)
    args = ap.parse_args()

    candles = load(args.db, args.symbol)
    cfg = SignalConfig(base_tf=args.base_tf, timeframes=(60, 120, 180, 300, 900))
    engine = SignalEngine(cfg)
    base = candles[args.base_tf]
    contrib: dict[str, list[float]] = defaultdict(list)
    strengths: dict[str, list[float]] = defaultdict(list)
    biases: dict[str, list[float]] = defaultdict(list)
    atr_ratios: list[float] = []
    silences: dict[str, int] = defaultdict(int)
    n = 0
    for i in range(59, len(base) - 1):
        entry_ts = int(base[i]["time"]) + args.base_tf
        windows = {
            tf: [c for c in bars if int(c["time"]) + tf <= entry_ts]
            for tf, bars in candles.items()
        }
        blocks, details = engine._blocks(windows, base=windows[args.base_tf], now=entry_ts + 1.0)
        n += 1
        for reason in details.get("silence", []):
            silences[reason.split(":")[0].split("(")[0].strip()[:50]] += 1
        atr = details.get("atr")
        price = base[i]["close"]
        if atr and price:
            atr_ratios.append(atr / price)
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
        for k, b in blocks.items():
            if k == "quality":
                continue
            e = max(0.0, min(1.0, b.bias * sign)) * b.strength
            contrib[k].append(e)
            strengths[k].append(b.strength)
            biases[k].append(b.bias * sign)
    print(f"баров: {n}")
    print("\n== Вклад блока (aligned*strength), среднее / p90 / max ==")
    for k in sorted(contrib):
        v = sorted(contrib[k])
        print(
            f"{k:16s} mean={statistics.mean(v):.3f} p90={v[int(len(v) * 0.9)]:.3f} "
            f"max={max(v):.3f} доля>0={sum(1 for x in v if x > 0) / len(v):.2f}"
        )
    print("\n== strength блоков ==")
    for k in sorted(strengths):
        v = sorted(strengths[k])
        print(f"{k:16s} mean={statistics.mean(v):.3f} p90={v[int(len(v) * 0.9)]:.3f} max={max(v):.3f}")
    print("\n== signed bias*sign ==")
    for k in sorted(biases):
        v = sorted(biases[k])
        print(f"{k:16s} mean={statistics.mean(v):+.3f} p10={v[int(len(v) * 0.1)]:+.3f} p90={v[int(len(v) * 0.9)]:+.3f}")
    if atr_ratios:
        v = sorted(atr_ratios)
        print(
            "\nATR/цена: min={:.6f} p1={:.6f} p5={:.6f} median={:.6f} p95={:.6f} max={:.6f}".format(
                v[0], v[int(len(v) * 0.01)], v[int(len(v) * 0.05)], v[len(v) // 2],
                v[int(len(v) * 0.95)], v[-1],
            )
        )
        for thr in (0.0002, 0.0003, 0.0004, 0.0006, 0.001):
            print(f"  доля баров с ATR/цена < {thr}: {sum(1 for x in v if x < thr) / len(v):.3f}")
    print("\n== причины молчания ==")
    for k, v in sorted(silences.items(), key=lambda kv: -kv[1]):
        print(f"  {v:6d}  {k}")


if __name__ == "__main__":
    main()
