"""Сводная таблица: порог -> сигналов -> winrate (out-of-sample half), по ТФ и парам."""

from __future__ import annotations

import argparse
import glob
import pickle

from scripts.analyze_recs import has_filter, wf
from scripts.calibrate import attach_outcomes, load, score_records, wilson
from otcbot.signals import SignalConfig

THRESHOLDS = (55, 60, 65, 70, 75, 80)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--recs", nargs="+", required=True)
    ap.add_argument("--db", default="data/calib2.sqlite3")
    ap.add_argument("--align-exp", type=float, default=0.6)
    ap.add_argument("--coverage-exp", type=float, default=0.5)
    ap.add_argument("--expiry", type=int, default=3)
    ap.add_argument("--min-confirmations", type=int, default=4)
    ap.add_argument("--use-filters", action="store_true", default=True)
    args = ap.parse_args()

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
        rows = attach_outcomes(rows, closes, args.expiry)
        valid = [r for r in rows if r.get("outcome") in (1, -1)]
        if args.use_filters:
            valid = [r for r in valid if not r["silence"]]
        if len(valid) < 50:
            print(f"\n{symbol} tf={base_tf}: слишком мало баров ({len(valid)}) — пропускаем")
            continue
        base = sum(1 for r in valid if r["outcome"] == 1) / len(valid)
        print(f"\n### {symbol} tf={base_tf} (экспирация {args.expiry} баров, баров после фильтров: {len(valid)})")
        print(f"базовая доля роста: {base:.3f}")
        for thr in THRESHOLDS:
            sel = [
                r
                for r in valid
                if r["score"] >= thr and r["confirmations"] >= args.min_confirmations
            ]
            if not sel:
                print(f"  score>={thr}: n=0")
                continue
            wins = sum(1 for r in sel if r["outcome"] == 1)
            lo_ci, hi_ci = wilson(wins, len(sel))
            print(
                f"  score>={thr}: n={len(sel):5d} winrate={wins / len(sel):.3f} "
                f"CI[{lo_ci:.3f},{hi_ci:.3f}]"
            )
        w = wf(valid, args.expiry, list(THRESHOLDS))
        if w:
            print(
                f"  walk-forward: порог={w['thr']} (in-sample wr={w['is_wr']:.3f}, n={w['is_n']}), "
                f"out-of-sample n={w['oos_n']} wr={w['oos_wr']:.3f} (базовая {w['oos_base']:.3f})"
            )


if __name__ == "__main__":
    main()
