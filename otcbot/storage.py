"""SQLite storage (aiosqlite) for ticks, candles, health checks and meta."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Iterable, Sequence

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS ticks (
    symbol      TEXT NOT NULL,
    time        INTEGER NOT NULL,
    price       REAL NOT NULL,
    received_at REAL NOT NULL,
    source      TEXT NOT NULL,
    PRIMARY KEY (symbol, time, price)
);
CREATE INDEX IF NOT EXISTS idx_ticks_time ON ticks(time);

CREATE TABLE IF NOT EXISTS candles (
    symbol     TEXT NOT NULL,
    tf         INTEGER NOT NULL,
    time       INTEGER NOT NULL,
    open       REAL NOT NULL,
    high       REAL NOT NULL,
    low        REAL NOT NULL,
    close      REAL NOT NULL,
    volume     REAL NOT NULL DEFAULT 0,
    tick_count INTEGER NOT NULL DEFAULT 0,
    closed     INTEGER NOT NULL DEFAULT 1,
    source     TEXT NOT NULL,
    received_at REAL,
    PRIMARY KEY (symbol, tf, time)
);
CREATE INDEX IF NOT EXISTS idx_candles_tf_time ON candles(symbol, tf, time);

CREATE TABLE IF NOT EXISTS health_checks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    component   TEXT NOT NULL,
    status      TEXT NOT NULL,
    latency_ms  REAL,
    detail      TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS counters (
    key   TEXT PRIMARY KEY,
    value REAL NOT NULL DEFAULT 0
);

-- Этап 2: сигналы, их исходы и прогоны бэктеста.
CREATE TABLE IF NOT EXISTS signals (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    pair           TEXT NOT NULL,
    direction      TEXT NOT NULL,
    entry_ts       INTEGER NOT NULL,
    expiry_ts      INTEGER NOT NULL,
    timeframe      INTEGER NOT NULL,
    score          REAL NOT NULL,
    strength_label TEXT NOT NULL,
    confirmations  TEXT NOT NULL DEFAULT '[]',
    reasons        TEXT NOT NULL DEFAULT '[]',
    components     TEXT NOT NULL DEFAULT '{}',
    data_age_sec   REAL,
    data_source    TEXT NOT NULL DEFAULT 'poll',
    latency_ms     REAL,
    quote_age_ms   REAL,
    payout         REAL,
    created_ts     REAL NOT NULL,
    user_result    TEXT,
    user_result_ts REAL
);
CREATE INDEX IF NOT EXISTS idx_signals_entry ON signals(entry_ts);
CREATE INDEX IF NOT EXISTS idx_signals_pair_tf ON signals(pair, timeframe);

CREATE TABLE IF NOT EXISTS signal_outcomes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id   INTEGER NOT NULL,
    result      TEXT NOT NULL,           -- UP / DOWN
    open_price  REAL NOT NULL,
    close_price REAL NOT NULL,
    result_ts   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outcomes_signal ON signal_outcomes(signal_id);

CREATE TABLE IF NOT EXISTS backtest_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_ts  REAL NOT NULL,
    finished_ts REAL,
    params      TEXT NOT NULL DEFAULT '{}',
    summary     TEXT NOT NULL DEFAULT '{}'
);
"""


def summarize_rows(rows: Sequence[dict]) -> dict[str, Any]:
    """Сводка по сигналам: счётчики, winrate, profit factor, expectancy.

    Ставка считается равной 1 условной единице: успех = +1, неудача = -1.
    Никакой «вероятности» здесь нет - только факт исходов из базы.
    """
    total = len(rows)
    wins = 0
    losses = 0
    pending = 0
    for row in rows:
        outcome = row.get("outcome") or row.get("user_result")
        if outcome == "UP":
            wins += 1
        elif outcome == "DOWN":
            losses += 1
        else:
            pending += 1
    resolved = wins + losses
    winrate = (wins / resolved) if resolved else None
    scores = [float(r["score"]) for r in rows if r.get("score") is not None]
    avg_score = (sum(scores) / len(scores)) if scores else None
    gross_win = float(wins)
    gross_loss = float(losses)
    pf = (gross_win / gross_loss) if gross_loss else (None if not gross_win else float("inf"))
    expectancy = ((wins - losses) / resolved) if resolved else None
    return {
        "signals": total,
        "resolved": resolved,
        "wins": wins,
        "losses": losses,
        "pending": pending,
        "winrate": winrate,
        "profit_factor": pf,
        "expectancy": expectancy,
        "avg_score": avg_score,
    }


class Storage:
    """Small async wrapper over aiosqlite with a tiny migration helper."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._db: aiosqlite.Connection | None = None

    async def connect(self) -> "Storage":
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.path)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA synchronous=NORMAL")
        await self._db.executescript(SCHEMA)
        await self._migrate()
        await self._db.commit()
        return self

    async def _migrate(self) -> None:
        """Идемпотентные добавления колонок (ALTER TABLE ADD COLUMN)."""
        wanted = {
            "signals": {
                "data_age_sec": "REAL",
                "components": "TEXT NOT NULL DEFAULT '{}'",
                "data_source": "TEXT NOT NULL DEFAULT 'poll'",
                "latency_ms": "REAL",
                "quote_age_ms": "REAL",
                "payout": "REAL",
                "entry_price": "REAL",
                "user_result": "TEXT",
                "user_result_ts": "REAL",
            }
        }
        for table, columns in wanted.items():
            cur = await self.db.execute(f"PRAGMA table_info({table})")  # noqa: S608 - fixed names
            existing = {row["name"] for row in await cur.fetchall()}
            await cur.close()
            for name, decl in columns.items():
                if name not in existing:
                    await self.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")  # noqa: S608

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    async def __aenter__(self) -> "Storage":
        return await self.connect()

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("storage is not connected")
        return self._db

    # -- writes -----------------------------------------------------------
    async def insert_tick(
        self,
        symbol: str,
        ts: int,
        price: float,
        received_at: float | None = None,
        source: str = "sse",
    ) -> None:
        await self.db.execute(
            "INSERT OR IGNORE INTO ticks(symbol, time, price, received_at, source) VALUES (?,?,?,?,?)",
            (symbol, int(ts), float(price), received_at if received_at is not None else time.time(), source),
        )
        await self.db.commit()

    async def insert_ticks(self, rows: Sequence[dict]) -> int:
        if not rows:
            return 0
        await self.db.executemany(
            "INSERT OR IGNORE INTO ticks(symbol, time, price, received_at, source) VALUES (:symbol,:time,:price,:received_at,:source)",
            [
                {
                    "symbol": r["symbol"],
                    "time": int(r["time"]),
                    "price": float(r["price"]),
                    "received_at": r.get("received_at") or time.time(),
                    "source": r.get("source", "sse"),
                }
                for r in rows
            ],
        )
        await self.db.commit()
        return len(rows)

    async def upsert_candles(self, rows: Iterable[dict]) -> int:
        rows = list(rows)
        if not rows:
            return 0
        await self.db.executemany(
            """
            INSERT INTO candles(symbol, tf, time, open, high, low, close, volume, tick_count, closed, source, received_at)
            VALUES (:symbol,:tf,:time,:open,:high,:low,:close,:volume,:tick_count,:closed,:source,:received_at)
            ON CONFLICT(symbol, tf, time) DO UPDATE SET
                open=excluded.open, high=excluded.high, low=excluded.low, close=excluded.close,
                volume=excluded.volume, tick_count=excluded.tick_count,
                closed=MAX(candles.closed, excluded.closed),
                source=excluded.source, received_at=excluded.received_at
            """,
            rows,
        )
        await self.db.commit()
        return len(rows)

    async def record_health(
        self,
        component: str,
        status: str,
        latency_ms: float | None = None,
        detail: Any = None,
    ) -> None:
        await self.db.execute(
            "INSERT INTO health_checks(ts, component, status, latency_ms, detail) VALUES (?,?,?,?,?)",
            (time.time(), component, status, latency_ms, json.dumps(detail, default=str) if detail is not None else None),
        )
        await self.db.commit()

    async def set_meta(self, key: str, value: str) -> None:
        await self.db.execute(
            "INSERT INTO meta(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        await self.db.commit()

    async def get_meta(self, key: str, default: str | None = None) -> str | None:
        cur = await self.db.execute("SELECT value FROM meta WHERE key=?", (key,))
        row = await cur.fetchone()
        await cur.close()
        return row["value"] if row else default

    async def clear_meta(self, key: str) -> None:
        await self.db.execute("DELETE FROM meta WHERE key=?", (key,))
        await self.db.commit()

    async def is_api_suspended(self) -> bool:
        """True, если провайдер закрыл доступ к API текущим тарифом (HTTP 402)."""
        value = await self.get_meta("api_suspended_at")
        return bool(value)

    async def bump_counter(self, key: str, delta: float = 1.0) -> None:
        await self.db.execute(
            "INSERT INTO counters(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=counters.value+excluded.value",
            (key, delta),
        )
        await self.db.commit()

    async def get_counters(self) -> dict[str, float]:
        cur = await self.db.execute("SELECT key, value FROM counters")
        rows = await cur.fetchall()
        await cur.close()
        return {r["key"]: r["value"] for r in rows}

    # -- reads ------------------------------------------------------------
    async def last_tick(self, symbol: str | None = None) -> dict | None:
        if symbol:
            cur = await self.db.execute(
                "SELECT * FROM ticks WHERE symbol=? ORDER BY time DESC, received_at DESC LIMIT 1", (symbol,)
            )
        else:
            cur = await self.db.execute(
                "SELECT * FROM ticks ORDER BY time DESC, received_at DESC LIMIT 1"
            )
        row = await cur.fetchone()
        await cur.close()
        return dict(row) if row else None

    async def last_candle(self, symbol: str, tf: int) -> dict | None:
        cur = await self.db.execute(
            "SELECT * FROM candles WHERE symbol=? AND tf=? ORDER BY time DESC LIMIT 1", (symbol, tf)
        )
        row = await cur.fetchone()
        await cur.close()
        return dict(row) if row else None

    async def candles(self, symbol: str, tf: int, limit: int = 20) -> list[dict]:
        cur = await self.db.execute(
            "SELECT * FROM candles WHERE symbol=? AND tf=? ORDER BY time DESC LIMIT ?",
            (symbol, tf, int(limit)),
        )
        rows = await cur.fetchall()
        await cur.close()
        return [dict(r) for r in reversed(rows)]

    async def candle_at(self, symbol: str, tf: int, time: int) -> dict | None:
        """Бар по времени начала (None - такого бара нет)."""
        cur = await self.db.execute(
            "SELECT * FROM candles WHERE symbol=? AND tf=? AND time=? LIMIT 1",
            (symbol, int(tf), int(time)),
        )
        row = await cur.fetchone()
        await cur.close()
        return dict(row) if row else None

    async def signals_after(self, signal_id: int, limit: int = 20) -> list[dict]:
        """Сигналы с id больше указанного (для автоматической рассылки)."""
        cur = await self.db.execute(
            "SELECT * FROM signals WHERE id > ? ORDER BY id LIMIT ?",
            (int(signal_id), int(limit)),
        )
        rows = await cur.fetchall()
        await cur.close()
        return [dict(r) for r in rows]

    async def max_signal_id(self) -> int:
        cur = await self.db.execute("SELECT MAX(id) AS m FROM signals")
        row = await cur.fetchone()
        await cur.close()
        return int(row["m"]) if row and row["m"] is not None else 0

    async def count(self, table: str) -> int:
        cur = await self.db.execute(f"SELECT COUNT(*) AS c FROM {table}")  # noqa: S608 - fixed table names
        row = await cur.fetchone()
        await cur.close()
        return int(row["c"]) if row else 0

    async def counts(self) -> dict[str, int]:
        out = {}
        for table in ("ticks", "candles", "health_checks"):
            out[table] = await self.count(table)
        return out

    async def recent_health(self, limit: int = 10) -> list[dict]:
        cur = await self.db.execute(
            "SELECT * FROM health_checks ORDER BY ts DESC LIMIT ?", (int(limit),)
        )
        rows = await cur.fetchall()
        await cur.close()
        return [dict(r) for r in rows]

    # -- сигналы (этап 2) --------------------------------------------------
    async def save_signal(self, signal: Any, created_ts: float | None = None) -> int:
        """Сохранить сигнал и вернуть его id."""
        data = signal.as_dict() if hasattr(signal, "as_dict") else dict(signal)
        await self.db.execute(
            """
            INSERT INTO signals(pair, direction, entry_ts, expiry_ts, timeframe, score,
                                strength_label, confirmations, reasons, components, data_age_sec,
                                data_source, latency_ms, quote_age_ms, payout, created_ts, entry_price)
            VALUES (:pair,:direction,:entry_ts,:expiry_ts,:timeframe,:score,:strength_label,
                    :confirmations,:reasons,:components,:data_age_sec,:data_source,:latency_ms,
                    :quote_age_ms,:payout,:created_ts,:entry_price)
            """,
            {
                "pair": data["pair"],
                "direction": data["direction"],
                "entry_ts": int(data["entry_ts"]),
                "expiry_ts": int(data["expiry_ts"]),
                "timeframe": int(data["timeframe"]),
                "score": float(data["score"]),
                "strength_label": data.get("strength_label", ""),
                "confirmations": json.dumps(data.get("confirmations", []), ensure_ascii=False),
                "reasons": json.dumps(data.get("reasons", []), ensure_ascii=False),
                "components": json.dumps(data.get("components", {}), ensure_ascii=False),
                "data_age_sec": data.get("data_age_sec"),
                "data_source": data.get("data_source", "poll"),
                "latency_ms": data.get("latency_ms"),
                "quote_age_ms": data.get("quote_age_ms"),
                "payout": data.get("payout"),
                "entry_price": data.get("entry_price"),
                "created_ts": created_ts if created_ts is not None else time.time(),
            },
        )
        await self.db.commit()
        cur = await self.db.execute("SELECT last_insert_rowid() AS id")
        row = await cur.fetchone()
        await cur.close()
        return int(row["id"])

    async def save_outcome(
        self,
        signal_id: int,
        result: str,
        open_price: float,
        close_price: float,
        result_ts: int,
    ) -> int:
        """Сохранить исход сигнала (UP/DOWN)."""
        await self.db.execute(
            "INSERT INTO signal_outcomes(signal_id, result, open_price, close_price, result_ts)"
            " VALUES (?,?,?,?,?)",
            (int(signal_id), result, float(open_price), float(close_price), int(result_ts)),
        )
        await self.db.commit()
        cur = await self.db.execute("SELECT last_insert_rowid() AS id")
        row = await cur.fetchone()
        await cur.close()
        return int(row["id"])

    async def mark_signal_result(self, signal_id: int, result: str) -> dict[str, Any]:
        """Идемпотентно зафиксировать ручную отметку исхода сигнала.

        Первая отметка сохраняется: повторное нажатие ничего не меняет.
        ``result`` - ``UP`` (выигрыш) или ``DOWN`` (проигрыш).
        """
        value = str(result).strip().upper()
        if value not in ("UP", "DOWN"):
            raise ValueError(f"неизвестный результат: {result!r}")
        row = await self.signal_by_id(int(signal_id))
        if row is None:
            return {"ok": False, "reason": "not_found", "result": None}
        existing = row.get("user_result")
        if existing:
            return {
                "ok": True,
                "changed": False,
                "result": existing,
                "signal_id": int(signal_id),
            }
        ts = time.time()
        await self.db.execute(
            "UPDATE signals SET user_result = ?, user_result_ts = ? WHERE id = ?",
            (value, ts, int(signal_id)),
        )
        await self.db.commit()
        return {
            "ok": True,
            "changed": True,
            "result": value,
            "signal_id": int(signal_id),
            "marked_ts": ts,
        }

    async def signal_by_id(self, signal_id: int) -> dict[str, Any] | None:
        cur = await self.db.execute(
            "SELECT * FROM signals WHERE id = ?", (int(signal_id),)
        )
        row = await cur.fetchone()
        await cur.close()
        return dict(row) if row else None

    async def manual_stats(self, days: int = 30) -> dict[str, Any]:
        """Статистика по ручной разметке сигналов (кнопки 🟢/🔴).

        Считаются только те сигналы, которые пользователь отметил сам.
        P&L в единицах ставки: выигрыш +payout%, проигрыш -1.
        Если payout неизвестен - P&L не показывается, только winrate.
        """
        since = time.time() - int(days) * 86400
        cur = await self.db.execute(
            "SELECT * FROM signals WHERE created_ts >= ? ORDER BY entry_ts",
            (since,),
        )
        rows = await cur.fetchall()
        await cur.close()
        signals = [dict(r) for r in rows]
        marked = [s for s in signals if s.get("user_result") in ("UP", "DOWN")]
        wins = sum(1 for s in marked if s["user_result"] == "UP")
        losses = sum(1 for s in marked if s["user_result"] == "DOWN")
        resolved = wins + losses
        winrate = (wins / resolved) if resolved else None

        def _group(key: str) -> dict[str, Any]:
            groups: dict[str, list[dict]] = {}
            for row in marked:
                groups.setdefault(str(row[key]), []).append(row)
            return {name: summarize_rows(rows_) for name, rows_ in sorted(groups.items())}

        pnl: float | None = None
        if resolved:
            total = 0.0
            known = True
            for row in marked:
                payout = row.get("payout")
                if payout is None:
                    known = False
                    break
                total += (float(payout) / 100.0) if row["user_result"] == "UP" else -1.0
            if known:
                pnl = total

        return {
            "period_days": int(days),
            "signals": len(signals),
            "marked": len(marked),
            "unmarked": len(signals) - len(marked),
            "wins": wins,
            "losses": losses,
            "winrate": winrate,
            "pnl_units": pnl,
            "by_pair": _group("pair"),
            "by_timeframe": _group("timeframe"),
            "by_direction": _group("direction"),
        }

    async def list_signals(
        self, limit: int = 50, pair: str | None = None, tf: int | None = None
    ) -> list[dict]:
        """История сигналов (с исходами, если они есть)."""
        sql = (
            "SELECT s.*, o.result AS outcome, o.open_price AS outcome_open_price,"
            " o.close_price AS outcome_close_price, o.result_ts AS outcome_ts"
            " FROM signals s LEFT JOIN signal_outcomes o ON o.signal_id = s.id"
        )
        params: list[Any] = []
        where = []
        if pair:
            where.append("s.pair = ?")
            params.append(pair)
        if tf is not None:
            where.append("s.timeframe = ?")
            params.append(int(tf))
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY s.entry_ts DESC, s.id DESC LIMIT ?"
        params.append(int(limit))
        cur = await self.db.execute(sql, params)
        rows = await cur.fetchall()
        await cur.close()
        out = []
        for row in rows:
            item = dict(row)
            for key in ("confirmations", "reasons"):
                try:
                    item[key] = json.loads(item.get(key) or "[]")
                except json.JSONDecodeError:
                    item[key] = []
            try:
                item["components"] = json.loads(item.get("components") or "{}")
            except json.JSONDecodeError:
                item["components"] = {}
            out.append(item)
        return out

    async def record_latency(self, kind: str, ms: float, window: int = 50) -> None:
        """Записать задержку (мс) по виду измерения: tick_db, bar_signal, tick_tg."""
        key = f"latency_{kind}"
        raw = await self.get_meta(key) or "[]"
        try:
            values = list(json.loads(raw))
        except (json.JSONDecodeError, TypeError):
            values = []
        values.append(float(ms))
        await self.set_meta(key, json.dumps(values[-window:]))

    async def latency_stats(self, kind: str) -> dict[str, Any]:
        """Статистика задержки по виду измерения."""
        raw = await self.get_meta(f"latency_{kind}")
        try:
            values = [float(v) for v in (json.loads(raw) if raw else [])]
        except (json.JSONDecodeError, TypeError):
            values = []
        if not values:
            return {"count": 0, "last_ms": None, "avg_ms": None, "min_ms": None, "max_ms": None}
        return {
            "count": len(values),
            "last_ms": values[-1],
            "avg_ms": sum(values) / len(values),
            "min_ms": min(values),
            "max_ms": max(values),
        }

    async def save_backtest_run(
        self, params: dict, summary: dict, started_ts: float | None = None, finished_ts: float | None = None
    ) -> int:
        await self.db.execute(
            "INSERT INTO backtest_runs(started_ts, finished_ts, params, summary) VALUES (?,?,?,?)",
            (
                started_ts if started_ts is not None else time.time(),
                finished_ts if finished_ts is not None else time.time(),
                json.dumps(params, ensure_ascii=False, default=str),
                json.dumps(summary, ensure_ascii=False, default=str),
            ),
        )
        await self.db.commit()
        cur = await self.db.execute("SELECT last_insert_rowid() AS id")
        row = await cur.fetchone()
        await cur.close()
        return int(row["id"])

    async def list_backtest_runs(self, limit: int = 10) -> list[dict]:
        cur = await self.db.execute(
            "SELECT * FROM backtest_runs ORDER BY id DESC LIMIT ?", (int(limit),)
        )
        rows = await cur.fetchall()
        await cur.close()
        out = []
        for row in rows:
            item = dict(row)
            for key in ("params", "summary"):
                try:
                    item[key] = json.loads(item.get(key) or "{}")
                except json.JSONDecodeError:
                    item[key] = {}
            out.append(item)
        return out

    async def stats_over(self, days: int = 30) -> dict[str, Any]:
        """Статистика по сигналам за последние ``days`` дней.

        Считается по реально сохранённым сигналам и их исходам.
        """
        import time as _time

        since = _time.time() - int(days) * 86400
        cur = await self.db.execute(
            "SELECT s.*, o.result AS outcome FROM signals s"
            " LEFT JOIN signal_outcomes o ON o.signal_id = s.id"
            " WHERE s.created_ts >= ? ORDER BY s.entry_ts",
            (since,),
        )
        rows = await cur.fetchall()
        await cur.close()
        signals = [dict(r) for r in rows]

        def _group(key: str) -> dict[str, Any]:
            groups: dict[str, list[dict]] = {}
            for row in signals:
                groups.setdefault(str(row[key]), []).append(row)
            return {
                name: summarize_rows(rows_) for name, rows_ in sorted(groups.items())
            }

        by_day: dict[str, Any] = {}
        by_week: dict[str, Any] = {}
        by_month: dict[str, Any] = {}
        for row in signals:
            ts = int(row["entry_ts"])
            day = _time.strftime("%Y-%m-%d", _time.gmtime(ts))
            week = _time.strftime("%Y-W%V", _time.gmtime(ts))
            month = _time.strftime("%Y-%m", _time.gmtime(ts))
            by_day.setdefault(day, []).append(row)
            by_week.setdefault(week, []).append(row)
            by_month.setdefault(month, []).append(row)

        payouts = [row.get("payout") for row in signals if row.get("payout") is not None]
        total_summary = summarize_rows(signals)
        from .payout import profitability as _profitability

        return {
            "period_days": int(days),
            "total": total_summary,
            "profitability": _profitability(
                total_summary["wins"], total_summary["losses"], payouts[0] if payouts else None
            ),
            "by_pair": _group("pair"),
            "by_timeframe": _group("timeframe"),
            "by_direction": _group("direction"),
            "by_day": {k: summarize_rows(v) for k, v in sorted(by_day.items())},
            "by_week": {k: summarize_rows(v) for k, v in sorted(by_week.items())},
            "by_month": {k: summarize_rows(v) for k, v in sorted(by_month.items())},
        }

    async def prune(self, tick_days: int = 7, candle_days: int = 120) -> dict[str, int]:
        now = time.time()
        tick_cut = now - tick_days * 86400
        candle_cut = now - candle_days * 86400
        cur = await self.db.execute("DELETE FROM ticks WHERE received_at < ?", (tick_cut,))
        deleted_ticks = cur.rowcount
        cur = await self.db.execute("DELETE FROM candles WHERE time < ?", (candle_cut,))
        deleted_candles = cur.rowcount
        await self.db.commit()
        return {"ticks": deleted_ticks, "candles": deleted_candles}
