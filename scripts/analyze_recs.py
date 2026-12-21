"""Анализ собранных записей: фильтры, бакеты, walk-forward, up/down."""

from __future__ import annotations

import argparse
import math
import pickle

from scripts.calibrate import attach_outcomes, load, report, score_records, wilson
from otcbot.signals import BLOCK_WEIGHTS, SignalConfig

FILTER_KEYS = (
    "рынок во флэте",
    "конфликт таймфреймов",
    "тренд старших ТФ в другую сторону",
    "конфликт индикаторов",
    "недостаточно подтверждений",
    "аномальная волатильность",
    "слишком низкий ATR",
)


def has_filter(row, key) -> bool:
    return any(key in s for s in row["silence"])


def wf(rows, expiry: int, thresholds):
    """walk-forward: порог выбирается на первой половине, проверяется на второй."""
    valid = [r for r in rows if r.get("outcome") in (1, -1)]
    valid.sort(key=lambda r: r["entry_ts"])
    half = len(valid) // 2
    is_, oos = valid[:half], valid[half:]
    best = None
    for thr in thresholds:
        sel = [r for r in is_ if r["score"] >= thr]
        if len(sel) < 20:
            continue
        wins = sum(1 for r in sel if r["outcome"] == 1)
        wr = wins / len(sel)
        if best is None or wr > best[1]:
            best = (thr, wr, len(sel))
    if best is None:
        return None
    thr = best[0]
    sel = [r for r in oos if r["score"] >= thr]
    wins = sum(1 for r in sel if r["outcome"] == 1)
    oos_wr = wins / len(sel) if sel else None
    base = sum(1 for r in oos if r["outcome"] == 1) / len(oos)
    return {
        "thr": thr,
        "is_wr": best[1],
        "is_n": best[2],
        "oos_n": len(sel),
        "oos_wr": oos_wr,
        "oos_base": base,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--recs", nargs="+", required=True)
    ap.add_argument("--db", default="data/calib2.sqlite3")
    ap.add_argument("--align-exp", type=float, default=0.6)
    ap.add_argument("--coverage-exp", type=float, default=0.5)
    ap.add_argument("--expiries", default="1,3,5")
    ap.add_argument("--min-confirmations", type=int, default=4)
    args = ap.parse_args()

    thresholds = [40, 45, 50, 55, 60, 65, 70, 75, 80, 85, 90]
    for path in args.recs:
        with open(path, "rb") as fh:
            blob = pickle.load(fh)
        symbol, base_tf = blob["symbol"], blob["base_tf"]
        candles = load(args.db, symbol)
        closes = [float(c["close"]) for c in candles[base_tf]]
        cfg = SignalConfig(
            base_tf=base_tf,
            score_alignment_exp=args.align_exp,
            score_coverage_exp=args.coverage_exp,
        )
        rows = score_records(blob["recs"], cfg, 0)
        # число подтверждений
        for row in rows:
            row["confirmations"] = sum(
                1
                for k, v in row["contributions"].items()
                if v >= cfg.confirmation_contribution and k != "quality"
            )
        for expiry in [int(x) for x in args.expiries.split(",")]:
            rows = attach_outcomes(rows, closes, expiry)
            report(rows, expiry, f"{symbol} tf={base_tf}")
            print("\n-- ablation фильтров (winrate баров, попавших под фильтр) --")
            for key in FILTER_KEYS:
                sel = [r for r in rows if r.get("outcome") in (1, -1) and has_filter(r, key)]
                if not sel:
                    continue
                wins = sum(1 for r in sel if r["outcome"] == 1)
                print(f"  {key:38s} n={len(sel):5d} winrate={wins / len(sel):.3f}")
            valid = [r for r in rows if r.get("outcome") in (1, -1)]
            base_wr = sum(1 for r in valid if r["outcome"] == 1) / len(valid)
            print(f"  {'ВСЕ БАРЫ':38s} n={len(valid):5d} winrate={base_wr:.3f}")
            print("\n-- фильтры: winrate оставшихся (прошедших) баров --")
            for key in FILTER_KEYS:
                sel = [
                    r for r in valid if not has_filter(r, key)
                ]
                if not sel:
                    continue
                wins = sum(1 for r in sel if r["outcome"] == 1)
                print(f"  без «{key}»: n={len(sel):5d} winrate={wins / len(sel):.3f}")
            # up/down
            ups = [r for r in valid if r["sign"] > 0]
            downs = [r for r in valid if r["sign"] < 0]
            for name, sel in (("BUY", ups), ("SELL", downs)):
                if sel:
                    wins = sum(1 for r in sel if r["outcome"] == 1)
                    print(f"  {name}: n={len(sel):5d} winrate(рост)={wins / len(sel):.3f}")
            # подтверждения
            print("\n-- порог + число подтверждений --")
            for mc in (0, 2, 4, 6):
                for thr in (60, 65, 70, 75, 80):
                    sel = [
                        r
                        for r in valid
                        if r["score"] >= thr and r["confirmations"] >= mc
                    ]
                    if len(sel) < 5:
                        continue
                    wins = sum(1 for r in sel if r["outcome"] == 1)
                    lo_ci, hi_ci = wilson(wins, len(sel))
                    print(
                        f"  conf>={mc} score>={thr:3d} n={len(sel):4d} winrate={wins / len(sel):.3f} "
                        f"CI[{lo_ci:.2f},{hi_ci:.2f}]"
                    )
            w = wf(rows, expiry, thresholds)
            print("\n-- walk-forward (выбор порога на 1-й половине, проверка на 2-й) --")
            print(f"  {w}")


if __name__ == "__main__":
    main()
