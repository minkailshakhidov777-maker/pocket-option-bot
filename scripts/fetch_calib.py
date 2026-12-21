"""Скачать реальные данные OTCFeed для калибровки (без покупок, Free-ключ).

Использование:
    python scripts/fetch_calib.py --key $OTCFEED_API_KEY --out data/calib2.sqlite3

Скачиваются символы po.EURUSD_otc, po.GBPUSD_otc, po.AUDUSD_otc на ТФ
1m/5m/15m; M2 и M3 собираются локально из минутных баров.
"""

from __future__ import annotations

import argparse
import sqlite3
import time
from pathlib import Path

import httpx

BASE_URL = "https://otcfeed.com"
SYMBOLS = ["po.EURUSD_otc", "po.GBPUSD_otc", "po.AUDUSD_otc"]
TFS = {"1m": 60, "5m": 300, "15m": 900}


def resample(bars: list[dict], tf: int) -> list[dict]:
    out: dict[int, dict] = {}
    for bar in bars:
        key = (int(bar["time"]) // tf) * tf
        cur = out.get(key)
        if cur is None:
            out[key] = {
                "time": key,
                "open": bar["open"],
                "high": bar["high"],
                "low": bar["low"],
                "close": bar["close"],
            }
        else:
            cur["high"] = max(cur["high"], bar["high"])
            cur["low"] = min(cur["low"], bar["low"])
            cur["close"] = bar["close"]
    return [out[k] for k in sorted(out)]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--key", required=True)
    ap.add_argument("--out", default="data/calib2.sqlite3")
    ap.add_argument("--base-url", default=BASE_URL)
    args = ap.parse_args()

    db = Path(args.out)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS candles (
            symbol TEXT NOT NULL, tf INTEGER NOT NULL, time INTEGER NOT NULL,
            open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL,
            close REAL NOT NULL, closed INTEGER NOT NULL DEFAULT 1,
            source TEXT NOT NULL,
            PRIMARY KEY (symbol, tf, time))"""
    )
    headers = {"Authorization": f"Bearer {args.key}"}
    with httpx.Client(timeout=90, headers=headers) as client:
        for symbol in SYMBOLS:
            for tf_name, tf in TFS.items():
                r = client.get(
                    f"{args.base_url}/v1/candles",
                    params={"symbol": symbol, "tf": tf_name, "limit": 5000},
                )
                r.raise_for_status()
                payload = r.json()
                bars = payload.get("candles") or []
                rows = [
                    (
                        symbol,
                        tf,
                        int(b["time"]),
                        float(b["open"]),
                        float(b["high"]),
                        float(b["low"]),
                        float(b["close"]),
                        1,
                        "otcfeed_fetch",
                    )
                    for b in bars
                    if b.get("complete", True)
                ]
                conn.executemany(
                    "INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?,?,?,?)", rows
                )
                conn.commit()
                print(f"{symbol} {tf_name}: {len(rows)} баров", flush=True)
                if tf == 60:
                    for sub in (120, 180):
                        sub_rows = [
                            (
                                symbol,
                                sub,
                                b["time"],
                                b["open"],
                                b["high"],
                                b["low"],
                                b["close"],
                                1,
                                "otcfeed_resample",
                            )
                            for b in resample(bars, sub)
                        ]
                        conn.executemany(
                            "INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?,?,?,?)",
                            sub_rows,
                        )
                        print(f"  -> {sub}s: {len(sub_rows)} баров", flush=True)
                time.sleep(0.3)
    conn.close()


if __name__ == "__main__":
    main()
