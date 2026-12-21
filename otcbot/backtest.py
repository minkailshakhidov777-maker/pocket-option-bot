"""Бэктест сигнального ядра по истории из SQLite.

Правила
-------
* сигнал на баре ``t`` строится только по данным до закрытия бара ``t``
  (для старших ТФ берутся только бары, закрывшиеся до ``t``);
* исход сигнала проверяется на ``expiry`` барах вперёд: вход = закрытие бара
  ``t``, выход = закрытие бара ``t + expiry``;
* все числа в отчёте - результат расчёта по этим данным. Ничего не
  «придумывается» и не подгоняется.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Sequence

from .signals import SignalConfig, SignalEngine

SCORE_BUCKETS = ((90, 100, "90+"), (80, 89, "80-89"), (70, 79, "70-79"), (60, 69, "60-69"))
MIN_CALIBRATION_SAMPLES = 30


@dataclass
class BacktestParams:
    """Параметры прогона."""

    pair: str = "EURUSD_otc"
    base_tf: int = 300
    expiry_bars: int = 3
    days: int = 30
    min_score: float = 70.0
    min_confirmations: int = 4
    walk_forward_ratio: float = 0.7
    timeframes: tuple[int, ...] = (60, 120, 180, 300, 900)
    # Нижний порог score, с которого вообще собираются сделки. Нужен, чтобы
    # walk-forward мог подобрать порог на всей сетке (60..85), а не только
    # на сделках, уже прошедших min_score.
    walk_forward_floor: float = 60.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "pair": self.pair,
            "base_tf": self.base_tf,
            "expiry_bars": self.expiry_bars,
            "days": self.days,
            "min_score": self.min_score,
            "min_confirmations": self.min_confirmations,
            "walk_forward_ratio": self.walk_forward_ratio,
            "walk_forward_floor": self.walk_forward_floor,
            "timeframes": list(self.timeframes),
        }


@dataclass
class Trade:
    """Один сигнал бэктеста и его исход."""

    entry_ts: int
    expiry_ts: int
    direction: str
    score: float
    timeframe: int
    entry_price: float
    exit_price: float
    result: str  # "UP" | "DOWN"
    pnl: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "entry_ts": self.entry_ts,
            "expiry_ts": self.expiry_ts,
            "direction": self.direction,
            "score": self.score,
            "timeframe": self.timeframe,
            "entry_price": self.entry_price,
            "exit_price": self.exit_price,
            "result": self.result,
            "pnl": self.pnl,
        }


@dataclass
class BacktestResult:
    """Итоги прогона."""

    params: dict[str, Any] = field(default_factory=dict)
    trades: list[Trade] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    calibration: list[dict[str, Any]] = field(default_factory=list)
    walk_forward: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "params": self.params,
            "summary": self.summary,
            "calibration": self.calibration,
            "walk_forward": self.walk_forward,
            "notes": self.notes,
            "trades": [t.as_dict() for t in self.trades],
        }


def _bucket_label(score: float) -> str:
    for low, high, label in SCORE_BUCKETS:
        if low <= score <= high:
            return label
    return "<60"


def summarize(trades: Sequence[Trade]) -> dict[str, Any]:
    """Winrate / profit factor / expectancy по сделкам (ставка = 1)."""
    n = len(trades)
    wins = sum(1 for t in trades if t.result == "UP")
    losses = n - wins
    winrate = (wins / n) if n else None
    gross_win = float(wins)
    gross_loss = float(losses)
    pf = (gross_win / gross_loss) if losses else (None if not wins else float("inf"))
    expectancy = ((wins - losses) / n) if n else None
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    for t in trades:
        equity += t.pnl
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    return {
        "signals": n,
        "wins": wins,
        "losses": losses,
        "winrate": winrate,
        "profit_factor": pf,
        "expectancy": expectancy,
        "max_drawdown": max_dd,
        "final_equity": equity,
    }


def calibrate(trades: Sequence[Trade]) -> list[dict[str, Any]]:
    """Калибровка: бакет score -> фактический winrate на истории.

    Если сигналов в бакете меньше ``MIN_CALIBRATION_SAMPLES`` - пишем
    честно «недостаточно данных», никаких процентов на глаз.
    """
    out: list[dict[str, Any]] = []
    for low, high, label in SCORE_BUCKETS:
        bucket = [t for t in trades if low <= t.score <= high]
        n = len(bucket)
        if n < MIN_CALIBRATION_SAMPLES:
            out.append(
                {
                    "bucket": label,
                    "signals": n,
                    "wins": sum(1 for t in bucket if t.result == "UP"),
                    "winrate": None,
                    "note": f"недостаточно данных для вероятности ({n} < {MIN_CALIBRATION_SAMPLES})",
                }
            )
            continue
        wins = sum(1 for t in bucket if t.result == "UP")
        out.append(
            {
                "bucket": label,
                "signals": n,
                "wins": wins,
                "winrate": wins / n,
                "note": f"фактический winrate на {n} сигналах",
            }
        )
    return out


def run_backtest(
    candles_by_tf: dict[int, Sequence[dict]],
    params: BacktestParams | None = None,
    now: float | None = None,
) -> BacktestResult:
    """Прогнать бэктест по истории."""
    params = params or BacktestParams()
    base = [c for c in (candles_by_tf.get(params.base_tf) or []) if int(c.get("closed", 1))]
    result = BacktestResult(params=params.as_dict())
    if len(base) < 60:
        result.notes.append(
            f"данных недостаточно: {len(base)} закрытых баров на базовом ТФ "
            f"(нужно минимум 60)"
        )
        result.summary = {"signals": 0, "note": "данных нет"}
        return result

    cfg = SignalConfig(
        pair=params.pair,
        base_tf=params.base_tf,
        timeframes=params.timeframes,
        min_score=min(params.min_score, params.walk_forward_floor),
        min_confirmations=params.min_confirmations,
        expiry_bars=params.expiry_bars,
        poll_interval_sec=10**9,  # в бэктесте возраст данных не блокирует расчёт
    )
    engine = SignalEngine(cfg)

    trades: list[Trade] = []
    skip_reasons: dict[str, int] = {}
    last_index = len(base) - 1 - params.expiry_bars
    for i in range(59, last_index + 1):
        bar = base[i]
        entry_ts = int(bar["time"]) + params.base_tf
        windows: dict[int, list[dict]] = {}
        for tf, bars in candles_by_tf.items():
            windows[tf] = [c for c in bars if int(c["time"]) + int(tf) <= entry_ts]
        # now = момент закрытия бара: возраст данных = ~1 секунда
        fake_now = entry_ts - cfg.utc_offset + 1.0
        outcome = engine.evaluate(windows, now=fake_now)
        if outcome.signal is None:
            for reason in outcome.silence_reasons:
                key = reason.split(":")[0].split("(")[0].strip()[:60]
                skip_reasons[key] = skip_reasons.get(key, 0) + 1
            continue
        signal = outcome.signal
        entry_price = float(bar["close"])
        exit_bar = base[i + params.expiry_bars]
        exit_price = float(exit_bar["close"])
        if exit_price == entry_price:
            continue
        result_up = exit_price > entry_price
        trades.append(
            Trade(
                entry_ts=entry_ts,
                expiry_ts=int(exit_bar["time"]) + params.base_tf,
                direction=signal.direction,
                score=signal.score,
                timeframe=params.base_tf,
                entry_price=entry_price,
                exit_price=exit_price,
                result="UP" if result_up else "DOWN",
                pnl=1.0 if result_up else -1.0,
            )
        )

    all_trades = trades
    signal_trades = [t for t in all_trades if t.score >= params.min_score]
    result.trades = signal_trades
    summary = summarize(signal_trades)
    summary["bars_used"] = len(base)
    summary["skip_reasons"] = skip_reasons
    summary["by_timeframe"] = {
        str(tf): summarize([t for t in signal_trades if t.timeframe == tf])
        for tf in sorted({t.timeframe for t in signal_trades})
    }
    result.summary = summary
    result.calibration = calibrate(all_trades)
    result.walk_forward = _walk_forward(all_trades, params)
    return result


def _walk_forward(trades: Sequence[Trade], params: BacktestParams) -> dict[str, Any]:
    """Walk-forward: подбор порога score на in-sample, проверка на out-of-sample."""
    if not trades:
        return {"note": "нет сигналов - walk-forward невозможен"}
    cut = int(len(trades) * params.walk_forward_ratio)
    if cut < 10 or len(trades) - cut < 5:
        return {
            "note": (
                f"слишком мало сигналов для walk-forward: {len(trades)} "
                f"(нужно минимум 15)"
            )
        }
    in_sample = trades[:cut]
    out_sample = trades[cut:]
    grid = [60.0, 65.0, 70.0, 75.0, 80.0, 85.0]
    best_threshold = params.min_score
    best = None
    for threshold in grid:
        subset = [t for t in in_sample if t.score >= threshold]
        if len(subset) < 20:
            continue
        stats = summarize(subset)
        expectancy = stats["expectancy"]
        if expectancy is None:
            continue
        if best is None or expectancy > best:
            best = expectancy
            best_threshold = threshold
    chosen = [t for t in out_sample if t.score >= best_threshold]
    baseline = summarize(out_sample)
    return {
        "in_sample_signals": len(in_sample),
        "out_of_sample_signals": len(out_sample),
        "learned_threshold": best_threshold,
        "in_sample": summarize([t for t in in_sample if t.score >= best_threshold]),
        "out_of_sample": summarize(chosen),
        "out_of_sample_baseline": {
            "signals": baseline["signals"],
            "winrate": baseline["winrate"],
            "note": "все сделки второй половины (порог не применялся) - базовая линия",
        },
        "note": "порог подобран на in-sample, проверен на out-of-sample",
    }


async def run_backtest_from_db(
    storage,
    params: BacktestParams | None = None,
) -> BacktestResult:
    """Загрузить историю из базы и прогнать бэктест."""
    params = params or BacktestParams()
    candles_by_tf: dict[int, list[dict]] = {}
    for tf in params.timeframes:
        bars = await storage.candles(params.pair, tf, limit=5000)
        if bars:
            candles_by_tf[tf] = bars
    if not candles_by_tf:
        result = BacktestResult(params=params.as_dict())
        result.notes.append("в базе нет свечей - бэктест невозможен")
        result.summary = {"signals": 0, "note": "данных нет"}
        return result
    result = run_backtest(candles_by_tf, params)
    result.notes.append(
        f"источник: SQLite, свечей в базе: "
        + ", ".join(f"tf{tf}={len(bars)}" for tf, bars in sorted(candles_by_tf.items()))
    )
    return result
