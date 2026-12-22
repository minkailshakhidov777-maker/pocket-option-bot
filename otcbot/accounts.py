"""Мультиаккаунт OTCFeed: учёт дневных лимитов и ротация пар.

У провайдера OTCFeed (Free) дневной лимит - 5 графиков (пар) на аккаунт.
Поэтому один аккаунт не может тянуть больше 5 инструментов за сутки.

Модуль держит пул аккаунтов и решает, какой аккаунт обслуживает какую
пару сегодня:

* у каждого аккаунта свой счётчик использованных графиков и свой счётчик
  запросов; сброс - по UTC-дате;
* если аккаунт уже открывал пару сегодня - он и обслуживает её дальше;
* если в аккаунте есть свободный слот - новая пара попадает туда
  (round-robin по кругу);
* если все слоты заняты - работает ротация: у самого старого графика
  освобождается слот и пару забирает этот аккаунт;
* если аккаунту пришёл HTTP 403 «daily chart limit» - аккаунт помечается
  исчерпанным до следующих суток, сбор идёт к следующему аккаунту.

Состояние пула сохраняется в SQLite (таблица ``meta``), поэтому после
перезапуска на Railway лимиты не сбрасываются.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

#: Дневной лимит графиков (пар) на один аккаунт OTCFeed Free.
DEFAULT_CHARTS_PER_ACCOUNT = 5

#: Ключ в таблице ``meta``, где лежит состояние пула.
STATE_KEY = "otcfeed_accounts_state"

#: Режим источника: запрос с ключом аккаунта.
MODE_KEY = "key"

#: Режим источника: публичный preview-уровень провайдера (без ключа).
MODE_PREVIEW = "preview"


def utc_day(now: float | None = None) -> str:
    """Текущая дата по UTC (YYYY-MM-DD) - по ней сбрасываются лимиты."""
    ts = time.time() if now is None else float(now)
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


@dataclass
class AccountState:
    """Состояние одного аккаунта за текущие сутки."""

    index: int
    charts: list[str] = field(default_factory=list)
    #: символ -> момент открытия графика (для ротации берём самый старый)
    opened: dict[str, float] = field(default_factory=dict)
    requests: int = 0
    exhausted: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "index": int(self.index),
            "charts": list(self.charts),
            "opened": {k: float(v) for k, v in self.opened.items()},
            "requests": int(self.requests),
            "exhausted": bool(self.exhausted),
        }

    @classmethod
    def from_dict(cls, data: Any, index: int = 0) -> "AccountState":
        if not isinstance(data, dict):
            return cls(index=index)
        charts = data.get("charts")
        charts = [str(x) for x in charts] if isinstance(charts, list) else []
        opened = data.get("opened")
        opened_map: dict[str, float] = {}
        if isinstance(opened, dict):
            for key, value in opened.items():
                try:
                    opened_map[str(key)] = float(value)
                except (TypeError, ValueError):
                    continue
        for symbol in charts:
            opened_map.setdefault(symbol, 0.0)
        try:
            requests = int(data.get("requests") or 0)
        except (TypeError, ValueError):
            requests = 0
        return cls(
            index=int(data.get("index", index)),
            charts=charts,
            opened=opened_map,
            requests=max(0, requests),
            exhausted=bool(data.get("exhausted")),
        )

    def oldest_chart(self) -> str | None:
        """Самый старый открытый график (по времени открытия)."""
        if not self.charts:
            return None
        return min(self.charts, key=lambda s: self.opened.get(s, 0.0))


class AccountPool:
    """Пул аккаунтов OTCFeed с дневными лимитами и ротацией пар."""

    def __init__(
        self,
        keys: list[str] | None = None,
        charts_limit: int = DEFAULT_CHARTS_PER_ACCOUNT,
        requests_limit: int = 2000,
    ) -> None:
        self.keys: list[str] = [str(k) for k in (keys or []) if str(k).strip()]
        self.charts_limit = max(1, int(charts_limit))
        self.requests_limit = max(1, int(requests_limit))
        self.day: str = utc_day()
        self.accounts: list[AccountState] = [
            AccountState(index=i) for i in range(len(self.keys))
        ]
        self._cursor = 0
        #: символ -> режим источника ("key" или "preview").
        self.modes: dict[str, str] = {}

    # -- размер пула ------------------------------------------------------
    @property
    def count(self) -> int:
        return len(self.accounts)

    @property
    def size(self) -> int:
        """Сколько пар пул в состоянии обслуживать (слоты × аккаунты)."""
        return self.count * self.charts_limit

    # -- смена суток ------------------------------------------------------
    def ensure_day(self, now: float | None = None) -> bool:
        """Сбросить счётчики, если сменилась UTC-дата. True - был сброс."""
        today = utc_day(now)
        if today == self.day:
            return False
        self.day = today
        self.accounts = [AccountState(index=i) for i in range(len(self.keys))]
        self._cursor = 0
        # Новые сутки - новые слоты: все символы возвращаются к ключам.
        self.modes.clear()
        return True

    # -- режим источника по символам --------------------------------------
    def mode_of(self, symbol: str) -> str:
        """Режим источника для пары: "key" (по умолчанию) или "preview".

        Проверяем смену UTC-суток: после сброса в 00:00 UTC дневной лимит
        графиков у провайдера снова доступен, поэтому все пары возвращаются
        к режиму "key".
        """
        self.ensure_day()
        return self.modes.get(symbol, MODE_KEY)

    def set_mode(self, symbol: str, mode: str) -> None:
        """Запомнить режим источника для пары."""
        self.modes[symbol] = mode

    def modes_map(self) -> dict[str, str]:
        """Карта режимов источника (для /status и сохранения в базу)."""
        return dict(self.modes)

    def has_free_slot(self) -> bool:
        """Есть ли аккаунт со свободным слотом графика.

        Если слот освободился (например, после сброса суток), символы
        можно снова опрашивать по ключу.
        """
        return any(
            not acc.exhausted and len(acc.charts) < self.charts_limit
            for acc in self.accounts
        )

    # -- выбор аккаунта ---------------------------------------------------
    def owner_of(self, symbol: str) -> int | None:
        """Аккаунт, который уже открывал эту пару сегодня."""
        for acc in self.accounts:
            if symbol in acc.charts:
                return acc.index
        return None

    def _requests_left(self, acc: AccountState) -> int:
        return max(0, self.requests_limit - acc.requests)

    def _has_slot(self, acc: AccountState) -> bool:
        return len(acc.charts) < self.charts_limit

    def pick_account(self, symbol: str, now: float | None = None) -> int | None:
        """Аккаунт, который обслужит пару. None - все аккаунты исчерпаны.

        Слоты не занимаются здесь - это делает ``open_chart`` после
        успешного запроса.
        """
        self.ensure_day(now)
        if not self.accounts:
            return None
        owner = self.owner_of(symbol)
        if owner is not None:
            acc = self.accounts[owner]
            if not acc.exhausted:
                return owner
        # Круговой обход: первый аккаунт со свободным слотом.
        total = len(self.accounts)
        for offset in range(total):
            idx = (self._cursor + offset) % total
            acc = self.accounts[idx]
            if acc.exhausted or self._requests_left(acc) <= 0:
                continue
            if self._has_slot(acc):
                # Следующий круг начнётся после этого аккаунта.
                self._cursor = (idx + 1) % total
                return idx
        # Слотов нет - ротация: освобождаем самый старый график.
        candidates = [
            acc
            for acc in self.accounts
            if not acc.exhausted and self._requests_left(acc) > 0 and acc.charts
        ]
        if not candidates:
            return None
        oldest = min(
            candidates,
            key=lambda a: (a.opened.get(a.oldest_chart() or "", 0.0), a.index),
        )
        return oldest.index

    def open_chart(self, index: int, symbol: str, now: float | None = None) -> None:
        """Засчитать открытый график (пару) у аккаунта.

        Если слотов нет - вытесняется самый старый график (ротация).
        """
        if not (0 <= index < len(self.accounts)):
            return
        acc = self.accounts[index]
        if symbol in acc.charts:
            return
        if not self._has_slot(acc):
            oldest = acc.oldest_chart()
            if oldest is not None:
                acc.charts.remove(oldest)
                acc.opened.pop(oldest, None)
        acc.charts.append(symbol)
        acc.opened[symbol] = time.time() if now is None else float(now)

    def note_request(self, index: int) -> None:
        """Засчитать запрос к API у аккаунта."""
        if 0 <= index < len(self.accounts):
            self.accounts[index].requests += 1

    def mark_exhausted(self, index: int) -> None:
        """Аккаунт упёрся в дневной лимит (HTTP 403 «daily chart limit»)."""
        if 0 <= index < len(self.accounts):
            self.accounts[index].exhausted = True

    def rotate_cursor(self, index: int) -> None:
        """Следующий круг обхода начинается после этого аккаунта."""
        if self.accounts:
            self._cursor = (index + 1) % len(self.accounts)

    def exhausted_accounts(self) -> int:
        """Сколько аккаунтов упёрлось в дневной лимит."""
        return sum(1 for acc in self.accounts if acc.exhausted)

    # -- состояние --------------------------------------------------------
    def status(self, now: float | None = None) -> list[dict[str, Any]]:
        """Состояние пула по каждому аккаунту (для /status)."""
        self.ensure_day(now)
        out: list[dict[str, Any]] = []
        for acc in self.accounts:
            out.append(
                {
                    "index": acc.index,
                    "charts_used": len(acc.charts),
                    "charts_limit": self.charts_limit,
                    "charts_remaining": max(0, self.charts_limit - len(acc.charts)),
                    "symbols": list(acc.charts),
                    "requests_used": acc.requests,
                    "requests_limit": self.requests_limit,
                    "requests_remaining": self._requests_left(acc),
                    "exhausted": acc.exhausted,
                }
            )
        return out

    def as_dict(self) -> dict[str, Any]:
        return {
            "day": self.day,
            "charts_limit": self.charts_limit,
            "requests_limit": self.requests_limit,
            "accounts": [acc.as_dict() for acc in self.accounts],
            "modes": dict(self.modes),
        }

    def load(self, data: Any) -> bool:
        """Восстановить состояние из сохранённого JSON. True - восстановлено."""
        if isinstance(data, (str, bytes)):
            import json as _json

            try:
                data = _json.loads(data)
            except (ValueError, TypeError):
                return False
        if not isinstance(data, dict):
            return False
        day = str(data.get("day") or "")
        raw_accounts = data.get("accounts")
        if not isinstance(raw_accounts, list):
            return False
        today = utc_day()
        # Состояние за прошлые сутки не восстанавливаем - лимиты нового дня.
        if day and day != today:
            self.ensure_day()
            return False
        self.day = day or today
        restored = [
            AccountState.from_dict(item, index=i)
            for i, item in enumerate(raw_accounts[: len(self.keys)])
        ]
        if len(restored) < len(self.accounts):
            for i in range(len(restored), len(self.accounts)):
                restored.append(AccountState(index=i))
        self.accounts = restored
        raw_modes = data.get("modes")
        modes: dict[str, str] = {}
        if isinstance(raw_modes, dict):
            for key, value in raw_modes.items():
                mode = str(value)
                if mode in (MODE_KEY, MODE_PREVIEW):
                    modes[str(key)] = mode
        self.modes = modes
        return True

    def save(self) -> dict[str, Any]:
        return self.as_dict()


def parse_keys(raw: str | None) -> list[str]:
    """Разобрать список ключей: JSON-массив или строка через запятую."""
    text = (raw or "").strip()
    if not text:
        return []
    if text.startswith("["):
        import json

        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, list):
            return [str(item).strip() for item in data if str(item).strip()]
    return [item.strip() for item in text.split(",") if item.strip()]


__all__ = [
    "DEFAULT_CHARTS_PER_ACCOUNT",
    "MODE_KEY",
    "MODE_PREVIEW",
    "STATE_KEY",
    "AccountPool",
    "AccountState",
    "parse_keys",
    "utc_day",
]
