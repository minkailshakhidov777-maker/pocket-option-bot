"""Configuration for otcbot.

Everything is read from environment variables (optionally from a .env file).
Nothing here ever buys anything or registers an account.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .accounts import parse_keys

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

# --- провайдеры котировок -------------------------------------------------
PROVIDER_OTCHARTS = "otcharts"
PROVIDER_OTCFEED = "otcfeed"
PROVIDERS = (PROVIDER_OTCHARTS, PROVIDER_OTCFEED)

BROKER_POCKETOPTION = "pocketoption"
BROKER_QUOTEX = "quotex"
BROKERS = (BROKER_POCKETOPTION, BROKER_QUOTEX)

#: База OTCFeed.
OTCFEED_BASE_URL = "https://otcfeed.com"

#: Задержка данных OTCFeed на бесплатном тарифе (минуты).
DEFAULT_DATA_DELAY_MIN = 15

#: Интервал опроса OTCFeed: чаще 5 минут бессмысленно (данные с задержкой).
#: Это такт планировщика: каждые N секунд он проверяет, какие пары пора
#: опросить; сам такт запросов не тратит.
DEFAULT_OTCFEED_POLL_INTERVAL_SEC = 300

#: Дневной лимит запросов OTCFeed Free на один ключ (подтверждено по
#: https://otcfeed.com/pricing и /docs: 50 запросов/сутки, сброс 00:00 UTC).
DEFAULT_OTCFEED_DAILY_REQUEST_LIMIT = 50

#: Старое имя (совместимость): лимит запросов, а не графиков.
DEFAULT_OTCFEED_DAILY_LIMIT = DEFAULT_OTCFEED_DAILY_REQUEST_LIMIT

#: Доля дневного лимита, которая остаётся как запас на служебные запросы
#: (/v1/symbols) и повторы. 0.1 -> рабочий потолок 45 запросов из 50 на ключ.
DEFAULT_OTCFEED_REQUEST_RESERVE_RATIO = 0.1

#: Ротация пар: приоритетные пары опрашиваются чаще остальных.
DEFAULT_OTCFEED_PRIORITY_INTERVAL_SEC = 3600
DEFAULT_OTCFEED_NORMAL_INTERVAL_SEC = 21600
DEFAULT_OTCFEED_PRIORITY_COUNT = 3

#: Дневной лимит графиков (пар) на один аккаунт OTCFeed Free.
DEFAULT_OTCFEED_CHARTS_PER_ACCOUNT = 5

#: Максимум аккаунтов OTCFeed, которые бот умеет использовать.
MAX_OTCFEED_ACCOUNTS = 3

#: Пары по умолчанию для OTCFeed (5 на аккаунт × 3 аккаунта = 15).
DEFAULT_OTCFEED_SYMBOLS = (
    "EURUSD_otc",
    "GBPUSD_otc",
    "USDJPY_otc",
    "USDCHF_otc",
    "AUDUSD_otc",
    "USDCAD_otc",
    "NZDUSD_otc",
    "EURGBP_otc",
    "EURJPY_otc",
    "GBPJPY_otc",
    "EURCHF_otc",
    "AUDJPY_otc",
    "CADJPY_otc",
    "CHFJPY_otc",
    "GBPCHF_otc",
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
    # --- провайдер котировок ---
    provider: str = PROVIDER_OTCHARTS
    broker: str = BROKER_POCKETOPTION
    otcfeed_api_key: str | None = None
    # Все ключи OTCFeed (первый - обратная совместимость с OTCFEED_API_KEY).
    otcfeed_api_keys: list[str] = field(default_factory=list)
    # Сколько аккаунтов OTCFeed используем.
    otcfeed_accounts: int = 1
    # Дневной лимит графиков (пар) на один аккаунт.
    otcfeed_charts_per_account: int = DEFAULT_OTCFEED_CHARTS_PER_ACCOUNT
    otcfeed_base_url: str = OTCFEED_BASE_URL
    otcfeed_poll_interval_sec: int = DEFAULT_OTCFEED_POLL_INTERVAL_SEC
    # Дневной лимит запросов на один ключ OTCFeed Free (50/сутки).
    otcfeed_daily_request_limit: int = DEFAULT_OTCFEED_DAILY_REQUEST_LIMIT
    # Доля лимита, оставляемая в запасе (0.1 -> потолок 45 из 50).
    otcfeed_request_reserve_ratio: float = DEFAULT_OTCFEED_REQUEST_RESERVE_RATIO
    # Приоритетные пары (опрашиваются чаще); по умолчанию первые 3 из SYMBOLS.
    otcfeed_priority_symbols: list[str] = field(default_factory=list)
    otcfeed_priority_interval_sec: int = DEFAULT_OTCFEED_PRIORITY_INTERVAL_SEC
    otcfeed_normal_interval_sec: int = DEFAULT_OTCFEED_NORMAL_INTERVAL_SEC
    # Режим preview: брать публичные данные провайдера (без ключа), когда
    # дневной лимит графиков исчерпан. 1 - включён (по умолчанию).
    otcfeed_preview: bool = True
    # задержка данных провайдера в минутах (OTCFeed Free = 15)
    data_delay_min: int = DEFAULT_DATA_DELAY_MIN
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
    # Порог «мёртвого» рынка: ATR/цена меньше этого - бар не торгуем.
    # Для OTC-реальности Pocket Option медианный ATR/цена на M1 ~0.00036
    # (1% квантиль ~0.00031), поэтому прежний порог 0.0004 резал ~13%
    # эпизодов истории. Новый порог 0.00025 ниже 1% квантиля реальной
    # истории. См. README, раздел «Калибровка score».
    signal_min_atr_ratio: float = 0.00025
    # Порог «рынка без волатильности»: ширина полос Боллинджера / ATR.
    signal_flat_width_atr_ratio: float = 1.5
    # Порог вклада блока, ниже которого блок не участвует в score.
    signal_min_block_contribution: float = 0.05
    # Показатели степени для шкалы score (см. otcbot.signals.compute_score).
    signal_score_alignment_exp: float = 0.45
    signal_score_coverage_exp: float = 0.4
    signal_score_quality_floor: float = 0.5
    # Порог вклада блока для попадания в список подтверждений.
    signal_confirmation_contribution: float = 0.30

    def __post_init__(self) -> None:
        # OTCFeed отдаёт время в настоящем UTC (без смещения часов брокера),
        # поэтому смещение обнуляем - иначе задержка считалась бы неверно.
        if self.provider == PROVIDER_OTCFEED and self.utc_offset == OTC_UTC_OFFSET:
            self.utc_offset = 0

    @property
    def otcfeed_daily_limit(self) -> int:
        """Совместимый синоним дневного лимита запросов на ключ."""
        return int(self.otcfeed_daily_request_limit)

    @property
    def otcfeed_effective_request_limit(self) -> int:
        """Рабочий потолок запросов на ключ с учётом запаса."""
        limit = max(1, int(self.otcfeed_daily_request_limit))
        reserve = min(max(float(self.otcfeed_request_reserve_ratio), 0.0), 0.9)
        return max(1, int(limit * (1.0 - reserve)))

    def poll_priority_symbols(self) -> list[str]:
        """Приоритетные пары для частого опроса (подмножество ``symbols``)."""
        configured = [s for s in self.otcfeed_priority_symbols if s in self.symbols]
        if configured:
            return configured
        return list(self.symbols[:DEFAULT_OTCFEED_PRIORITY_COUNT])

    def otcfeed_budget(self) -> dict[str, float | int]:
        """Оценка суточного бюджета опроса OTCFeed при текущих настройках.

        Считает восстановление (один запрос на пару) и плановые опросы
        приоритетных и обычных пар. Не учитывает preview-режим (он без ключа).
        """
        priority = self.poll_priority_symbols()
        priority_set = set(priority)
        normal = [s for s in self.symbols if s not in priority_set]
        p_int = max(1, int(self.otcfeed_priority_interval_sec))
        n_int = max(1, int(self.otcfeed_normal_interval_sec))
        priority_day = len(priority) * (86400.0 / p_int + 1.0)
        normal_day = len(normal) * (86400.0 / n_int + 1.0)
        planned = priority_day + normal_day
        accounts = max(1, min(int(self.otcfeed_accounts), MAX_OTCFEED_ACCOUNTS))
        per_key_cap = self.otcfeed_effective_request_limit
        return {
            "symbols": len(self.symbols),
            "priority_symbols": len(priority),
            "normal_symbols": len(normal),
            "priority_interval_sec": p_int,
            "normal_interval_sec": n_int,
            "planned_requests_per_day": round(planned, 1),
            "accounts": accounts,
            "effective_limit_per_key": per_key_cap,
            "effective_limit_total": per_key_cap * accounts,
            "headroom": round(per_key_cap * accounts - planned, 1),
        }

    @property
    def active_api_key(self) -> str | None:
        """Ключ активного провайдера."""
        if self.provider == PROVIDER_OTCFEED:
            if self.otcfeed_api_keys:
                return self.otcfeed_api_keys[0]
            return self.otcfeed_api_key
        return self.api_key

    @property
    def otcfeed_keys(self) -> list[str]:
        """Ключи OTCFeed, которые реально используются (с учётом числа аккаунтов)."""
        keys = list(self.otcfeed_api_keys)
        if not keys and self.otcfeed_api_key:
            keys = [self.otcfeed_api_key]
        count = max(1, min(int(self.otcfeed_accounts), MAX_OTCFEED_ACCOUNTS))
        return keys[:count]

    @property
    def max_symbols(self) -> int:
        """Сколько пар бот в состоянии тянуть (слоты × аккаунты)."""
        if self.provider != PROVIDER_OTCFEED:
            return len(self.symbols)
        accounts = max(1, len(self.otcfeed_keys))
        return accounts * max(1, int(self.otcfeed_charts_per_account))

    @property
    def has_api_key(self) -> bool:
        return bool(self.active_api_key)

    @property
    def offline(self) -> bool:
        """True when no live data can be fetched (no API key)."""
        return not self.has_api_key

    @property
    def poll_interval(self) -> int:
        """Интервал опроса активного провайдера (в секундах)."""
        if self.provider == PROVIDER_OTCFEED:
            return max(1, int(self.otcfeed_poll_interval_sec))
        return max(1, int(self.poll_interval_sec))

    @property
    def stale_threshold_sec(self) -> float:
        """Порог «данные устарели».

        Для OTCFeed данные отстают на 15 минут, поэтому порог должен быть
        больше задержки, иначе бот считал бы свежие данные устаревшими.
        """
        if self.provider == PROVIDER_OTCFEED:
            return max(float(self.stale_after_sec), float(self.data_delay_min) * 60.0 + 120.0)
        return float(self.stale_after_sec)

    @property
    def signal_max_data_age_sec(self) -> int | None:
        """Порог возраста данных для сигнального ядра (None - по умолчанию)."""
        if self.provider != PROVIDER_OTCFEED:
            return None
        return int(self.data_delay_min) * 60 + 2 * self.poll_interval + 120

    @property
    def delayed(self) -> bool:
        """Есть ли у провайдера задержка данных."""
        return self.provider == PROVIDER_OTCFEED and self.data_delay_min > 0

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
    provider = (os.getenv("PROVIDER") or PROVIDER_OTCHARTS).strip().lower()
    if provider not in PROVIDERS:
        provider = PROVIDER_OTCHARTS
    broker = (os.getenv("BROKER") or BROKER_POCKETOPTION).strip().lower()
    if broker not in BROKERS:
        broker = BROKER_POCKETOPTION
    tfs = _env_list("TF", [str(t) for t in DEFAULT_TIMEFRAMES])
    timeframes = []
    for item in tfs:
        try:
            timeframes.append(int(item))
        except ValueError:
            continue
    # Пары: SYMBOLS (список) важнее SYMBOL (одна/несколько через запятую).
    symbols = _env_list("SYMBOLS", ()) or _env_list("SYMBOL", ())
    # Ключи OTCFeed: OTCFEED_API_KEYS (список) + OTCFEED_API_KEY (обратная
    # совместимость, первый аккаунт).
    otcfeed_keys = parse_keys(os.getenv("OTCFEED_API_KEYS"))
    legacy_key = (os.getenv("OTCFEED_API_KEY") or "").strip()
    if legacy_key and legacy_key not in otcfeed_keys:
        otcfeed_keys.insert(0, legacy_key)
    accounts = _env_int("OTCFEED_ACCOUNTS", len(otcfeed_keys) or 1)
    accounts = max(1, min(accounts, MAX_OTCFEED_ACCOUNTS, len(otcfeed_keys) or 1))
    if not symbols and provider == PROVIDER_OTCFEED:
        symbols = list(DEFAULT_OTCFEED_SYMBOLS[: accounts * DEFAULT_OTCFEED_CHARTS_PER_ACCOUNT])
    chosen_symbols = symbols or ["EURUSD_otc"]
    priority_symbols = _env_list("OTCFEED_PRIORITY_SYMBOLS", ())
    if not priority_symbols:
        priority_symbols = chosen_symbols[:DEFAULT_OTCFEED_PRIORITY_COUNT]
    # Новое имя OTCFEED_DAILY_REQUEST_LIMIT важнее старого OTCFEED_DAILY_LIMIT.
    request_limit = _env_int(
        "OTCFEED_DAILY_REQUEST_LIMIT",
        _env_int("OTCFEED_DAILY_LIMIT", DEFAULT_OTCFEED_DAILY_REQUEST_LIMIT),
    )
    return Config(
        api_key=os.getenv("OTCHARTS_API_KEY") or None,
        telegram_token=os.getenv("TELEGRAM_BOT_TOKEN") or None,
        db_path=os.getenv("DB_PATH") or "data/otcbot.sqlite3",
        venue=os.getenv("VENUE") or "otc",
        symbols=chosen_symbols,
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
        provider=provider,
        broker=broker,
        otcfeed_api_key=os.getenv("OTCFEED_API_KEY") or None,
        otcfeed_api_keys=otcfeed_keys,
        otcfeed_accounts=accounts,
        otcfeed_charts_per_account=_env_int(
            "OTCFEED_CHARTS_PER_ACCOUNT", DEFAULT_OTCFEED_CHARTS_PER_ACCOUNT
        ),
        otcfeed_base_url=os.getenv("OTCFEED_BASE_URL") or OTCFEED_BASE_URL,
        otcfeed_poll_interval_sec=_env_int(
            "OTCFEED_POLL_INTERVAL_SEC", DEFAULT_OTCFEED_POLL_INTERVAL_SEC
        ),
        otcfeed_daily_request_limit=request_limit,
        otcfeed_request_reserve_ratio=_env_float(
            "OTCFEED_REQUEST_RESERVE_RATIO", DEFAULT_OTCFEED_REQUEST_RESERVE_RATIO
        ),
        otcfeed_priority_symbols=priority_symbols,
        otcfeed_priority_interval_sec=_env_int(
            "OTCFEED_PRIORITY_INTERVAL_SEC", DEFAULT_OTCFEED_PRIORITY_INTERVAL_SEC
        ),
        otcfeed_normal_interval_sec=_env_int(
            "OTCFEED_NORMAL_INTERVAL_SEC", DEFAULT_OTCFEED_NORMAL_INTERVAL_SEC
        ),
        otcfeed_preview=(os.getenv("OTCFEED_PREVIEW") or "1").strip().lower()
        not in ("0", "false", "no", "off"),
        data_delay_min=_env_int("DATA_DELAY_MIN", DEFAULT_DATA_DELAY_MIN),
        request_timeout=_env_float("REQUEST_TIMEOUT", 20.0),
        stale_after_sec=_env_int("STALE_AFTER_SEC", 60),
        tick_retention_days=_env_int("TICK_RETENTION_DAYS", 7),
        candle_retention_days=_env_int("CANDLE_RETENTION_DAYS", 120),
        dry_run=(os.getenv("DRY_RUN") or "").strip().lower() in ("1", "true", "yes"),
        signal_base_tf=_env_int("SIGNAL_BASE_TF", 300),
        min_score=_env_float("MIN_SCORE", 70.0),
        min_confirmations=_env_int("MIN_CONFIRMATIONS", 4),
        expiry_bars=_env_int("EXPIRY_BARS", 3),
        signal_min_atr_ratio=_env_float("SIGNAL_MIN_ATR_RATIO", 0.00025),
        signal_flat_width_atr_ratio=_env_float("SIGNAL_FLAT_WIDTH_ATR_RATIO", 1.5),
        signal_min_block_contribution=_env_float("SIGNAL_MIN_BLOCK_CONTRIBUTION", 0.05),
        signal_score_alignment_exp=_env_float("SIGNAL_SCORE_ALIGNMENT_EXP", 0.45),
        signal_score_coverage_exp=_env_float("SIGNAL_SCORE_COVERAGE_EXP", 0.4),
        signal_score_quality_floor=_env_float("SIGNAL_SCORE_QUALITY_FLOOR", 0.5),
        signal_confirmation_contribution=_env_float("SIGNAL_CONFIRMATION_CONTRIBUTION", 0.30),
    )


def signal_overrides(cfg: Config) -> dict:
    """Дополнительные параметры сигнального ядра, взятые из конфига.

    Используется во всех местах, где создаётся ``SignalConfig``
    (analysis, collector, cli), чтобы калиброванные значения не
    расходились между путями запуска.
    """
    return {
        "min_atr_ratio": cfg.signal_min_atr_ratio,
        "flat_width_atr_ratio": cfg.signal_flat_width_atr_ratio,
        "min_block_contribution": cfg.signal_min_block_contribution,
        "score_alignment_exp": cfg.signal_score_alignment_exp,
        "score_coverage_exp": cfg.signal_score_coverage_exp,
        "score_quality_floor": cfg.signal_score_quality_floor,
        "confirmation_contribution": cfg.signal_confirmation_contribution,
    }


def db_path(cfg: Config) -> Path:
    path = Path(cfg.db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path
