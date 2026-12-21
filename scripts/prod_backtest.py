"""Прогон production-бэктеста (otcbot.backtest) по реальным данным из SQLite."""

from __future__ import annotations

import argparse
import sqlite3

from otcbot.backtest import BacktestParams, run_backtest

TF_LIST = (60, 120, 180, 300, 900)


def load(db: str, symbol: str) -> dict[int, list[dict]]:
    conn = sqlite3.connect(db)
    out: dict[int, list[dict]] = {}
    for tf in TF_LIST:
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
    ap.add_argument("--symbols", default="po.EURUSD_otc,po.GBPUSD_otc,po.AUDUSD_otc")
    ap.add_argument("--base-tfs", default="60,120,180,300")
    ap.add_argument("--expiry", type=int, default=3)
    ap.add_argument("--min-score", type=float, default=70.0)
    ap.add_argument("--min-confirmations", type=int, default=4)
    args = ap.parse_args()

    for symbol in args.symbols.split(","):
        candles = load(args.db, symbol)
        for base_tf in [int(x) for x in args.base_tfs.split(",")]:
            params = BacktestParams(
                pair=symbol,
                base_tf=base_tf,
                expiry_bars=args.expiry,
                min_score=args.min_score,
                min_confirmations=args.min_confirmations,
            )
            res = run_backtest(candles, params)
            s = res.summary
            print(f"\n=== {symbol} base_tf={base_tf} expiry={args.expiry} ===")
            print(
                f"сигналов: {s['signals']} winrate={s['winrate']} PF={s['profit_factor']} "
                f"expectancy={s['expectancy']} maxDD={s['max_drawdown']}"
            )
            print("  бакеты: " + " | ".join(
                f"{c['bucket']}: n={c['signals']} wr={c['winrate']}" for c in res.calibration
            ))
            wf = res.walk_forward
            print(f"  walk-forward: {wf}")
            print(f"  причины молчания (топ-5): {sorted(s['skip_reasons'].items(), key=lambda kv: -kv[1])[:5]}")


if __name__ == "__main__":
    main()
