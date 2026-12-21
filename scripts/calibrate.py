"""Калибровка score на реальных данных OTCFeed.

Собирает по каждому бару вклады блоков (один раз), кэширует их в pickle и
затем считает score/фильтры/winrate для разных параметров без повторного
пересчёта индикаторов.

    PYTHONPATH=. python scripts/calibrate.py collect --db data/calib2.sqlite3 \
        --symbol po.EURUSD_otc --base-tf 60 --out data/recs_po_EURUSD_otc_60.pkl
    PYTHONPATH=. python scripts/calibrate.py report --rec data/recs_po_EURUSD_otc_60.pkl
"""

from __future__ import annotations

import argparse
import math
import pickle
import sqlite3
import statistics
from bisect import bisect_right

from otcbot.signals import BLOCK_WEIGHTS, SignalConfig, SignalEngine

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


def collect(symbol: str, db: str, base_tf: int) -> list[dict]:
    from scripts.research import CachedIndicators, patch  # локальный импорт

    candles = load(db, symbol)
    cache = CachedIndicators(candles)
    patch(cache)
    cfg = SignalConfig(base_tf=base_tf, timeframes=TF_LIST, poll_interval_sec=10**9)
    engine = SignalEngine(cfg)
    base = candles[base_tf]
    times = {tf: [int(b["time"]) for b in bars] for tf, bars in candles.items()}
    recs: list[dict] = []
    for i in range(59, len(base)):
        entry_ts = int(base[i]["time"]) + base_tf
        windows = {tf: bars[: bisect_right(times[tf], entry_ts - tf)] for tf, bars in candles.items()}
        blocks, details = engine._blocks(windows, base=windows[base_tf], now=entry_ts + 1.0)
        recs.append(
            {
                "i": i,
                "entry_ts": entry_ts,
                "blocks": {k: (b.bias, b.strength) for k, b in blocks.items()},
                "silence": list(details.get("silence", [])),
                "atr": details.get("atr"),
                "atr_median": details.get("atr_median"),
                "bb_rank": details.get("bb_width_rank"),
                "price": float(base[i]["close"]),
            }
        )
    return recs


def score_records(recs, cfg: SignalConfig, expiry: int, base: list[float] | None = None):
    """Считает score и исход сделки для каждого бара."""
    out = []
    for rec in recs:
        blocks = rec["blocks"]
        bull = sum(
            BLOCK_WEIGHTS.get(k, 0) * abs(b[0]) * b[1] for k, b in blocks.items() if b[0] > 0
        )
        bear = sum(
            BLOCK_WEIGHTS.get(k, 0) * abs(b[0]) * b[1] for k, b in blocks.items() if b[0] < 0
        )
        sign = 1.0 if bull > bear else -1.0
        contributions = {}
        for k, (bias, strength) in blocks.items():
            w = BLOCK_WEIGHTS.get(k, 0.0)
            if w <= 0:
                continue
            contributions[k] = max(-1.0, min(1.0, bias * sign)) * strength
        part = {k: v for k, v in contributions.items() if abs(v) >= cfg.min_block_contribution}
        coverage = sum(BLOCK_WEIGHTS[k] for k in part)
        alignment = (
            sum(BLOCK_WEIGHTS[k] * v for k, v in part.items()) / coverage if coverage else 0.0
        )
        quality = blocks.get("quality", (0.0, 1.0))[1]
        alignment = max(0.0, alignment)
        raw = alignment * (coverage ** cfg.score_coverage_exp)
        score = 100.0 * (raw ** cfg.score_alignment_exp) * (
            cfg.score_quality_floor + (1 - cfg.score_quality_floor) * quality
        )
        out.append(
            {
                "i": rec["i"],
                "entry_ts": rec["entry_ts"],
                "score": score,
                "alignment": alignment,
                "coverage": coverage,
                "quality": quality,
                "sign": sign,
                "silence": rec["silence"],
                "atr": rec["atr"],
                "atr_median": rec["atr_median"],
                "bb_rank": rec["bb_rank"],
                "price": rec.get("price"),
                "contributions": contributions,
            }
        )
    return out


def attach_outcomes(rows, closes: list[float], expiry: int) -> list[dict]:
    for row in rows:
        i = row["i"]
        if i + expiry >= len(closes):
            row["outcome"] = None
            continue
        entry = closes[i]
        exit_ = closes[i + expiry]
        row["outcome"] = 1 if exit_ > entry else (-1 if exit_ < entry else 0)
    return rows


def wilson(wins: int, n: int) -> tuple[float, float]:
    if n == 0:
        return (0.0, 1.0)
    z = 1.96
    p = wins / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, centre - half), min(1.0, centre + half))


def report(rows, expiry: int, label: str) -> None:
    valid = [r for r in rows if r.get("outcome") in (1, -1)]
    print(f"\n===== {label} (экспирация {expiry} баров, n={len(valid)}) =====")
    scores = sorted(r["score"] for r in valid)
    if not scores:
        return
    print(
        "score: p10={:.1f} p50={:.1f} p75={:.1f} p90={:.1f} p99={:.1f} max={:.1f}".format(
            scores[int(len(scores) * 0.10)],
            scores[int(len(scores) * 0.50)],
            scores[int(len(scores) * 0.75)],
            scores[int(len(scores) * 0.90)],
            scores[int(len(scores) * 0.99)],
            scores[-1],
        )
    )
    print("бакет      n     winrate  95% CI (успех = цена выросла)")
    for lo, hi, name in ((90, 100, "90+"), (80, 89, "80-89"), (70, 79, "70-79"),
                         (60, 69, "60-69"), (0, 59, "<60")):
        sel = [r for r in valid if lo <= r["score"] <= hi]
        if not sel:
            print(f"{name:8s} {0:5d}      -")
            continue
        wins = sum(1 for r in sel if r["outcome"] == 1)
        wr = wins / len(sel)
        lo_ci, hi_ci = wilson(wins, len(sel))
        print(f"{name:8s} {len(sel):5d}  {wr:7.3f}   [{lo_ci:.3f}, {hi_ci:.3f}]")
    print("порог    n     winrate   (все бары, без фильтров молчания)")
    for thr in (55, 60, 65, 70, 75, 80, 85, 90):
        sel = [r for r in valid if r["score"] >= thr]
        if not sel:
            print(f"  {thr:3d} {0:5d}      -")
            continue
        wins = sum(1 for r in sel if r["outcome"] == 1)
        print(f"  {thr:3d} {len(sel):5d}  {wins / len(sel):7.3f}")
    # децили score
    print("дециль score -> winrate (проверка монотонности):")
    valid_sorted = sorted(valid, key=lambda r: r["score"])
    step = max(1, len(valid_sorted) // 10)
    for d in range(10):
        chunk = valid_sorted[d * step : (d + 1) * step]
        if not chunk:
            continue
        wins = sum(1 for r in chunk if r["outcome"] == 1)
        print(f"  D{d + 1}: n={len(chunk):5d} score {chunk[0]['score']:.1f}-{chunk[-1]['score']:.1f} winrate={wins / len(chunk):.3f}")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect")
    c.add_argument("--db", default="data/calib2.sqlite3")
    c.add_argument("--symbol", default="po.EURUSD_otc")
    c.add_argument("--base-tf", type=int, default=60)
    c.add_argument("--out", required=True)
    r = sub.add_parser("report")
    r.add_argument("--rec", required=True)
    r.add_argument("--db", default="data/calib2.sqlite3")
    r.add_argument("--symbol", default="po.EURUSD_otc")
    r.add_argument("--base-tf", type=int, default=60)
    r.add_argument("--expiries", default="1,3,5")
    r.add_argument("--align-exp", type=float, default=1.0)
    r.add_argument("--coverage-exp", type=float, default=0.5)
    args = ap.parse_args()

    if args.cmd == "collect":
        recs = collect(args.symbol, args.db, args.base_tf)
        with open(args.out, "wb") as fh:
            pickle.dump({"symbol": args.symbol, "base_tf": args.base_tf, "recs": recs}, fh)
        print(f"сохранено {len(recs)} записей в {args.out}")
        return

    with open(args.rec, "rb") as fh:
        blob = pickle.load(fh)
    symbol = blob["symbol"]
    base_tf = blob["base_tf"]
    candles = load(args.db, symbol)
    closes = [float(c["close"]) for c in candles[base_tf]]
    cfg = SignalConfig(
        base_tf=base_tf,
        score_alignment_exp=args.align_exp,
        score_coverage_exp=args.coverage_exp,
    )
    rows = score_records(blob["recs"], cfg, 0)
    for expiry in [int(x) for x in args.expiries.split(",")]:
        rows = attach_outcomes(rows, closes, expiry)
        report(rows, expiry, f"{symbol} tf={base_tf}")


if __name__ == "__main__":
    main()
