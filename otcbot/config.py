"""Configuration for otcbot.

Everything is read from environment variables (optionally from a .env file).
Nothing here ever buys anything or registers an account.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

try:  # python-dotenv is optional at runtime
    from dotenv import load_dotenv

    load_dotenv(override=False)
except Exception:  # pragma: no cover - dotenv missing is not fatal
    pass

# Broker clock of the Pocket Option "otc" book runs two hours ahead of UTC.
OTC_UTC_OFFSET = 7200

# Timeframes supported by the otc book (seconds).
OTC_TIMEFRAMES = (5, 15, 30, 60, 120, 180, 300, 600, 900, 1800, 3600, 14400)

# Our own aggregation timeframes: M1, M2, M3, M5, M15.
DEFAULT_TIMEFRAMES = (60, 120, 180, 300, 900)

USER_AGENT = (
    "pocket-otc-bot/0.1 (OTCharts API client; +https://github.com/otcharts/otcharts-python)"
)


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_list(name: str, default: tuple[str, ...]) -> list[str]:
    raw = os.getenv(name)
    if not raw:
        return list(default)
    return [item.strip() for item in raw.split(",") if item.strip()]


@dataclass
class Config:
    """Runtime configuration."""

    api_key: str | None = None
    telegram_token: str | None = None
    db_path: str = "data/otcbot.sqlite3"
    venue: str = "otc"
    symbols: list[str] = field(default_factory=lambda: ["EURUSD_otc"])
    mode: str = "poll"  # "poll" (Free) | "sse" (Lite)
    # задан ли MODE явно в окружении (иначе режим выбирается автоматически)
    mode_explicit: bool = False
    # "auto" - режим выбирается по ответу /v1/usage (Lite -> sse, Free -> poll)
    live_mode: str = "auto"  # auto | free | lite
    # 4,5 часа: на Free это ~160 запросов в месяц при квоте 200
    poll_interval_sec: int = 16200
    timeframes: list[int] = field(default_factory=lambda: list(DEFAULT_TIMEFRAMES))
    # timeframes fetched with REST in poll mode (each request costs quota)
    poll_timeframes: list[int] = field(default_factory=lambda: [60])
    # сколько баров забираем одним запросом (M1) - остальные ТФ агрегируем сами
    poll_limit: int = 5000
    # доля квоты, при которой опрос приостанавливается (0.8 = 160 из 200)
    quota_warn_ratio: float = 0.8
    # как часто проверять /v1/usage (в секундах); по умолчанию - раз в окно опроса
    # проверка /v1/usage - раз в сутки (30 проверок в месяц)
    usage_check_interval_sec: int = 86400
    base_url: str = "https://otcharts.com"
    utc_offset: int = OTC_UTC_OFFSET
    request_timeout: float = 20.0
    stream_timeout: float = 90.0
    backoff_base: float = 1.0
    backoff_max: float = 60.0
    stale_after_sec: int = 60
    tick_retention_days: int = 7
    candle_retention_days: int = 120
    heartbeat_interval_sec: int = 30
    dry_run: bool = False
    # параметры сигнального ядра
    signal_base_tf: int = 300
    min_score: float = 70.0
    min_confirmations: int = 4
    expiry_bars: int = 3

    @property
    def has_api_key(self) -> bool:
        return bool(self.api_key)

    @property
    def offline(self) -> bool:
        """True when no live data can be fetched (no API key)."""
        return not self.has_api_key

    def to_utc(self, broker_ts: int) -> int:
        """Convert a broker-clock timestamp (otc book) to real UTC seconds."""
        if self.venue == "otc":
            return broker_ts - self.utc_offset
        return broker_ts

    def to_broker(self, utc_ts: int) -> int:
        if self.venue == "otc":
            return utc_ts + self.utc_offset
        return utc_ts


def load_config(env: dict[str, str] | None = None) -> Config:
    """Build a Config from the environment (env overrides win when given)."""
    if env:
        os.environ.update({k: v for k, v in env.items() if v is not None})
    mode = (os.getenv("MODE") or "poll").strip().lower()
    if mode not in ("poll", "sse"):
        mode = "poll"
    mode_explicit = bool((os.getenv("MODE") or "").strip())
    live_mode = (os.getenv("LIVE_MODE") or "auto").strip().lower()
    if live_mode not in ("auto", "free", "lite"):
        live_mode = "auto"
    tfs = _env_list("TF", [str(t) for t in DEFAULT_TIMEFRAMES])
    timeframes = []
    for item in tfs:
        try:
            timeframes.append(int(item))
        except ValueError:
            continue
    return Config(
        api_key=os.getenv("OTCHARTS_API_KEY") or None,
        telegram_token=os.getenv("TELEGRAM_BOT_TOKEN") or None,
        db_path=os.getenv("DB_PATH") or "data/otcbot.sqlite3",
        venue=os.getenv("VENUE") or "otc",
        symbols=_env_list("SYMBOL", ("EURUSD_otc",)),
        mode=mode,
        mode_explicit=mode_explicit,
        live_mode=live_mode,
        poll_interval_sec=_env_int("POLL_INTERVAL_SEC", 16200),
        timeframes=timeframes or list(DEFAULT_TIMEFRAMES),
        poll_timeframes=[
            tf for tf in (int(x) for x in _env_list("POLL_TF", ("60",)) if x.isdigit())
        ] or [60],
        poll_limit=_env_int("POLL_LIMIT", 5000),
        quota_warn_ratio=_env_float("QUOTA_WARN_RATIO", 0.8),
        usage_check_interval_sec=_env_int("USAGE_CHECK_INTERVAL_SEC", 86400),
        base_url=os.getenv("OTCHARTS_BASE_URL") or "https://otcharts.com",
        request_timeout=_env_float("REQUEST_TIMEOUT", 20.0),
        stale_after_sec=_env_int("STALE_AFTER_SEC", 60),
        tick_retention_days=_env_int("TICK_RETENTION_DAYS", 7),
        candle_retention_days=_env_int("CANDLE_RETENTION_DAYS", 120),
        dry_run=(os.getenv("DRY_RUN") or "").strip().lower() in ("1", "true", "yes"),
        signal_base_tf=_env_int("SIGNAL_BASE_TF", 300),
        min_score=_env_float("MIN_SCORE", 70.0),
        min_confirmations=_env_int("MIN_CONFIRMATIONS", 4),
        expiry_bars=_env_int("EXPIRY_BARS", 3),
    )


def db_path(cfg: Config) -> Path:
    path = Path(cfg.db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path
