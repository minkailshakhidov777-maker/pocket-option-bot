"""Абляции фильтров на закэшированных реальных данных.

Показывает winrate по группам «бары, отсечённые фильтром» vs «остальные»,
чтобы честно ответить, что даёт каждый фильтр (или вредит).
"""

from __future__ import annotations

import argparse
import pickle

from scripts.calibrate import SignalConfig, attach_outcomes, load, score_records


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--recs", nargs="+", required=True)
    ap.add_argument("--db", default="data/calib2.sqlite3")
    ap.add_argument("--expiry", type=int, default=3)
    ap.add_argument("--align-exp", type=float, default=0.45)
    ap.add_argument("--coverage-exp", type=float, default=0.4)
    args = ap.parse_args()

    cfg = SignalConfig(
        score_alignment_exp=args.align_exp, score_coverage_exp=args.coverage_exp
    )
    rows = []
    for path in sorted(args.recs):
        with open(path, "rb") as fh:
            blob = pickle.load(fh)
        symbol, base_tf = blob["symbol"], blob["base_tf"]
        candles = load(args.db, symbol)
        closes = [float(c["close"]) for c in candles[base_tf]]
        scored = score_records(blob["recs"], cfg, 0)
        for r in scored:
            r["symbol"] = symbol
            r["base_tf"] = base_tf
        rows.extend(attach_outcomes(scored, closes, args.expiry))
    rows = [r for r in rows if r.get("outcome") in (1, -1)]
    print(f"эпизодов с исходом: {len(rows)}")

    def stat(name, sel):
        if not sel:
            print(f"  {name}: пусто")
            return
        wins = sum(1 for r in sel if r["outcome"] == 1)
        print(f"  {name}: n={len(sel):5d} winrate={wins / len(sel):.4f}")

    # --- фильтр ATR / цена (ATR в долях цены) ---
    for thr in (0.0002, 0.00025, 0.0003, 0.0004):
        stat(f"ATR/цена < {thr} (отсечено)", [r for r in rows if r["atr"] / r["price"] < thr])
        stat(f"ATR/цена >= {thr} (осталось)", [r for r in rows if r["atr"] / r["price"] >= thr])
    # --- фильтр флэта ---
    stat("флэт (bb_rank < 0.20)", [r for r in rows if r["bb_rank"] < 0.20])
    stat("не флэт (bb_rank >= 0.20)", [r for r in rows if r["bb_rank"] >= 0.20])
    # --- прочие причины молчания ---
    reasons = sorted({s for r in rows for s in r["silence"]})
    for reason in reasons:
        stat(f"причина: {reason}", [r for r in rows if reason in r["silence"]])
    stat("без молчания", [r for r in rows if not r["silence"]])


if __name__ == "__main__":
    main()
