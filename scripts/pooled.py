"""Сводный (pooled) анализ по всем парам и ТФ + walk-forward по объединённой истории."""

from __future__ import annotations

import argparse
import glob
import math
import pickle

from scripts.calibrate import attach_outcomes, load, score_records, wilson
from otcbot.signals import SignalConfig

THRESHOLDS = (55, 60, 65, 70, 75, 80)


def z_test(wins: int, n: int, p0: float) -> float:
    if n == 0:
        return 0.0
    p = wins / n
    se = math.sqrt(p0 * (1 - p0) / n)
    return (p - p0) / se if se else 0.0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--recs", nargs="+", required=True)
    ap.add_argument("--db", default="data/calib2.sqlite3")
    ap.add_argument("--align-exp", type=float, default=0.6)
    ap.add_argument("--coverage-exp", type=float, default=0.5)
    ap.add_argument("--expiry", type=int, default=3)
    ap.add_argument("--min-confirmations", type=int, default=4)
    args = ap.parse_args()

    by_tf: dict[int, list] = {}
    for path in sorted(args.recs):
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
        for row in rows:
            row["confirmations"] = sum(
                1
                for k, v in row["contributions"].items()
                if v >= cfg.confirmation_contribution and k != "quality"
            )
            row["symbol"] = symbol
        rows = attach_outcomes(rows, closes, args.expiry)
        valid = [r for r in rows if r.get("outcome") in (1, -1) and not r["silence"]]
        by_tf.setdefault(base_tf, []).extend(valid)

    all_rows: list = []
    for tf, rows in sorted(by_tf.items()):
        base = sum(1 for r in rows if r["outcome"] == 1) / len(rows)
        print(f"\n### пул по base_tf={tf} (пары: EURUSD/GBPUSD/AUDUSD), n={len(rows)}, базовая доля роста={base:.3f}")
        for thr in THRESHOLDS:
            sel = [r for r in rows if r["score"] >= thr and r["confirmations"] >= args.min_confirmations]
            if not sel:
                print(f"  score>={thr}: n=0")
                continue
            wins = sum(1 for r in sel if r["outcome"] == 1)
            lo_ci, hi_ci = wilson(wins, len(sel))
            print(
                f"  score>={thr}: n={len(sel):5d} winrate={wins / len(sel):.3f} "
                f"CI[{lo_ci:.3f},{hi_ci:.3f}] z={z_test(wins, len(sel), base):+.2f}"
            )
        all_rows.extend(rows)

    base = sum(1 for r in all_rows if r["outcome"] == 1) / len(all_rows)
    print(f"\n### ПУЛ ПО ВСЕМУ (n={len(all_rows)}), базовая доля роста={base:.3f}")
    for thr in THRESHOLDS:
        sel = [r for r in all_rows if r["score"] >= thr and r["confirmations"] >= args.min_confirmations]
        if not sel:
            continue
        wins = sum(1 for r in sel if r["outcome"] == 1)
        lo_ci, hi_ci = wilson(wins, len(sel))
        print(
            f"  score>={thr}: n={len(sel):5d} winrate={wins / len(sel):.3f} "
            f"CI[{lo_ci:.3f},{hi_ci:.3f}] z={z_test(wins, len(sel), base):+.2f}"
        )
    # walk-forward на объединённой истории (по времени внутри каждой пары)
    for thr in THRESHOLDS:
        halves = []
        for symbol in sorted({r["symbol"] for r in all_rows}):
            rows = sorted([r for r in all_rows if r["symbol"] == symbol], key=lambda r: r["entry_ts"])
            half = len(rows) // 2
            halves.append((rows[:half], rows[half:]))
        is_sel = [r for a, b in halves for r in a if r["score"] >= thr and r["confirmations"] >= args.min_confirmations]
        oos_sel = [r for a, b in halves for r in b if r["score"] >= thr and r["confirmations"] >= args.min_confirmations]
        oos_base = [r for a, b in halves for r in b]
        if len(is_sel) < 20 or len(oos_sel) < 20:
            print(f"  wf score>={thr}: недостаточно сигналов (is={len(is_sel)}, oos={len(oos_sel)})")
            continue
        iw = sum(1 for r in is_sel if r["outcome"] == 1) / len(is_sel)
        ow = sum(1 for r in oos_sel if r["outcome"] == 1) / len(oos_sel)
        ob = sum(1 for r in oos_base if r["outcome"] == 1) / len(oos_base)
        lo_ci, hi_ci = wilson(sum(1 for r in oos_sel if r["outcome"] == 1), len(oos_sel))
        print(
            f"  wf score>={thr}: is wr={iw:.3f} (n={len(is_sel)}) | OOS n={len(oos_sel)} wr={ow:.3f} "
            f"CI[{lo_ci:.3f},{hi_ci:.3f}] базовая={ob:.3f} z={z_test(sum(1 for r in oos_sel if r['outcome'] == 1), len(oos_sel), ob):+.2f}"
        )


if __name__ == "__main__":
    main()
