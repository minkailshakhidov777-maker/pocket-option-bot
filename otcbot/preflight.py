"""Preflight check: are the two secrets in place and do they work?

Prints names, masked prefixes and lengths - never the values themselves.
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field

import httpx

logging.getLogger("httpx").setLevel(logging.WARNING)  # request URLs carry the bot token

from .config import PROVIDER_OTCFEED, Config, db_path, load_config
from .otcharts import OtChartsClient, OtChartsError
from .providers import resolve_symbol


def mask(value: str | None) -> str:
    """Show only the first 8 characters and the length. Never the secret."""
    if not value:
        return "MISSING"
    head = value[:8]
    return f"{head}{'*' * 6} (len={len(value)})"


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


@dataclass
class Report:
    checks: list[Check] = field(default_factory=list)

    def add(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append(Check(name, ok, detail))

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks)

    def render(self) -> str:
        lines = ["PRE-FLIGHT CHECK", "=" * 46]
        for c in self.checks:
            mark = "OK  " if c.ok else "FAIL"
            lines.append(f"[{mark}] {c.name}" + (f" - {c.detail}" if c.detail else ""))
        lines.append("=" * 46)
        lines.append("RESULT: " + ("all checks passed" if self.ok else "some checks failed"))
        lines.append("Secret values are never printed here.")
        return "\n".join(lines)


async def _check_telegram(token: str | None) -> tuple[bool, str]:
    if not token:
        return False, "TELEGRAM_BOT_TOKEN is not set"
    url = f"https://api.telegram.org/bot{token}/getMe"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(url)
        if resp.status_code == 200:
            data = resp.json()
            name = (data.get("result") or {}).get("username") or "?"
            return True, f"bot is valid, @username={name}"
        if resp.status_code == 404:
            return False, "Telegram rejected the token (404)"
        return False, f"Telegram HTTP {resp.status_code}"
    except Exception as exc:  # network, DNS, timeout
        return False, f"cannot reach Telegram: {type(exc).__name__}"


async def _check_otcfeed(cfg: Config) -> tuple[bool, str]:
    if not cfg.otcfeed_api_key:
        return False, "OTCFEED_API_KEY is not set"
    try:
        from .otcfeed import OtcfeedClient

        async with OtcfeedClient(
            cfg.otcfeed_api_key, base_url=cfg.otcfeed_base_url, timeout=cfg.request_timeout
        ) as client:
            symbols = await client.fetch_symbols()
    except Exception as exc:  # noqa: BLE001
        return False, f"cannot reach OTCFeed: {type(exc).__name__}: {exc}"
    names = [s.get("symbol") for s in symbols if isinstance(s, dict)]
    detail = f"plan=free, delay={cfg.data_delay_min} min, symbols={len(names)}"
    if cfg.provider == PROVIDER_OTCFEED:
        remote = resolve_symbol(PROVIDER_OTCFEED, cfg.broker, cfg.symbols[0]) if cfg.symbols else ""
        if remote and names and remote not in names:
            detail += f" | symbol {remote} not in OTCFeed list"
            return False, detail
        detail += f" | symbol ok: {remote}"
    return True, detail


async def _check_otcharts(cfg: Config) -> tuple[bool, str]:
    if not cfg.api_key:
        return False, "OTCHARTS_API_KEY is not set"
    try:
        async with OtChartsClient(cfg.api_key, base_url=cfg.base_url, timeout=cfg.request_timeout) as client:
            usage = await client.fetch_usage()
            symbols = await client.fetch_symbols(cfg.venue)
    except OtChartsError as exc:
        return False, f"OTCharts error: {exc}"
    except Exception as exc:
        return False, f"cannot reach OTCharts: {type(exc).__name__}"
    plan = usage.get("plan") or usage.get("tier") or "unknown"
    used = usage.get("requests_used", usage.get("used", "?"))
    limit = usage.get("requests_limit", usage.get("limit", "?"))
    names = [s.get("symbol") for s in (symbols.get("symbols") or []) if isinstance(s, dict)]
    detail = f"plan={plan} requests={used}/{limit}"
    if names:
        have = [s for s in cfg.symbols if s in names]
        if cfg.symbols and not have:
            detail += f" | symbols on this book: {names[:8]}"
            return False, detail
        detail += f" | symbols ok: {have}"
    return True, detail


def run_preflight(cfg: Config | None = None) -> Report:
    cfg = cfg or load_config()
    report = Report()
    if cfg.provider == PROVIDER_OTCFEED:
        report.add("OTCFEED_API_KEY present", bool(cfg.otcfeed_api_key), mask(cfg.otcfeed_api_key))
    else:
        report.add("OTCHARTS_API_KEY present", bool(cfg.api_key), mask(cfg.api_key))
    report.add("PROVIDER", True, f"{cfg.provider} (broker={cfg.broker})")
    report.add("TELEGRAM_BOT_TOKEN present", bool(cfg.telegram_token), mask(cfg.telegram_token))
    report.add("MODE", True, cfg.mode + (" (SSE needs the paid Lite plan)" if cfg.mode == "sse" else ""))
    report.add("SYMBOL", True, ", ".join(cfg.symbols))
    path = db_path(cfg)
    parent = os.path.dirname(str(path)) or "."
    writable = os.access(parent, os.W_OK) if os.path.isdir(parent) else False
    report.add("DB_PATH writable", writable, str(path))
    return report


async def run_preflight_async(cfg: Config | None = None) -> Report:
    cfg = cfg or load_config()
    report = run_preflight(cfg)
    tg_ok, tg_detail = await _check_telegram(cfg.telegram_token)
    report.add("Telegram token works", tg_ok, tg_detail)
    api_ok, api_detail = (
        await _check_otcfeed(cfg)
        if cfg.provider == PROVIDER_OTCFEED
        else await _check_otcharts(cfg)
    )
    report.add(
        "OTCFeed key works" if cfg.provider == PROVIDER_OTCFEED else "OTCharts key works",
        api_ok,
        api_detail,
    )
    return report
