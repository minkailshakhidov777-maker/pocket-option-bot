"""A local mock of the OTCharts API.

Used by the offline selftest and by the integration tests: it serves the
documented REST endpoints and a real SSE stream, and can be told to drop the
stream connection after N ticks so the reconnect logic can be exercised
without an API key and without any live data.

Nothing here pretends to be live data - the mock is always labelled as such.
"""

from __future__ import annotations

import json
import math
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

BASE_PRICE = 1.1000
TICK_SECONDS = 1


def mock_price(index: int) -> float:
    """Deterministic pseudo price series."""
    wave = 0.0010 * math.sin(index / 50.0)
    step = 0.00005 * (((index * 37) % 17) - 8) / 8.0
    return round(BASE_PRICE + wave + step, 5)


class MockState:
    """Shared state of the mock server."""

    def __init__(self, start_ts: int | None = None) -> None:
        # one hour of history so that REST candles are not empty
        self.start_ts = int(start_ts if start_ts is not None else time.time() - 3600)
        self.tick_index = self.current_index
        self.lock = threading.Lock()
        self.ticks_served = 0
        self.streams_opened = 0
        self.requests_served = 0
        self.drop_after_ticks = 0  # 0 = never drop
        self.fail_candles = False

    @property
    def current_index(self) -> int:
        """Virtual tick index that follows the wall clock (1 tick per second)."""
        return max(0, int(time.time()) - self.start_ts)

    def next_ticks(self, count: int) -> list[tuple[int, float]]:
        out = []
        with self.lock:
            for _ in range(count):
                idx = self.tick_index
                self.tick_index += 1
                out.append((self.start_ts + idx * TICK_SECONDS, mock_price(idx)))
        return out

    def tick_series(self, start_index: int, count: int) -> list[tuple[int, float]]:
        out = []
        for i in range(start_index, start_index + count):
            out.append((self.start_ts + i * TICK_SECONDS, mock_price(i)))
        return out


def _candles_for(state: MockState, symbol: str, tf: int, limit: int, before: int | None):
    """Build candles out of the deterministic tick series."""
    newest_index = max(state.tick_index, state.current_index) - 1
    if newest_index < 0:
        return []
    # walk back bar by bar
    bars = []
    bar_end_index = newest_index
    while len(bars) < limit:
        bar_time = (state.start_ts + bar_end_index * TICK_SECONDS) // tf * tf
        bar_start_index = (bar_time - state.start_ts) // TICK_SECONDS
        if bar_start_index < 0:
            break
        if before is not None and bar_time >= before:
            bar_end_index = bar_start_index - 1
            continue
        ticks = state.tick_series(bar_start_index, bar_end_index - bar_start_index + 1)
        if not ticks:
            break
        prices = [p for _, p in ticks]
        bars.append(
            {
                "time": bar_time,
                "open": prices[0],
                "high": max(prices),
                "low": min(prices),
                "close": prices[-1],
                "volume": float(len(prices)),
            }
        )
        bar_end_index = bar_start_index - 1
        if bar_end_index < 0:
            break
    bars.reverse()
    return bars


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # silence default logging
    def log_message(self, fmt, *args):  # noqa: D401
        pass

    @property
    def state(self) -> MockState:
        return self.server.state  # type: ignore[attr-defined]

    def _json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        self.state.requests_served += 1
        path = parsed.path
        if path == "/v1/usage":
            self._json(
                {
                    "plan": "api_free",
                    "planName": "Free",
                    "expires": None,
                    "books": ["otc"],
                    "requests": {"used": 3, "quota": 200, "remaining": 197, "resets": int(time.time()) + 3600},
                    "streams": {"open": 0, "limit": 0, "instrumentsPerStream": 0},
                    "keys": 1,
                }
            )
            return
        if path == "/v1/venues":
            self._json(
                {
                    "venues": [
                        {"id": "otc", "open": True, "timeframes": [5, 15, 30, 60, 120, 180, 300, 600, 900, 1800, 3600, 14400]},
                        {"id": "forex", "open": False},
                    ]
                }
            )
            return
        if path == "/v1/symbols":
            self._json(
                {
                    "venue": (query.get("venue") or ["otc"])[0],
                    "count": 1,
                    "symbols": [
                        {"symbol": "EURUSD_otc", "name": "EUR/USD OTC", "payout": None, "isOtc": True, "open": True}
                    ],
                }
            )
            return
        if path == "/v1/candles":
            if self.state.fail_candles:
                self._json({"error": "mock failure"}, status=500)
                return
            symbol = (query.get("symbol") or ["EURUSD_otc"])[0]
            tf = int((query.get("tf") or ["60"])[0])
            limit = int((query.get("limit") or ["300"])[0])
            before = query.get("before")
            before_ts = int(before[0]) if before else None
            bars = _candles_for(self.state, symbol, tf, limit, before_ts)
            self._json(
                {
                    "candles": bars,
                    "count": len(bars),
                    "interval": f"{tf}s",
                    "symbol": symbol,
                    "gaps": {"runs": 0, "missingBars": 0},
                }
            )
            return
        if path == "/v1/stream":
            self._stream(query)
            return
        self._json({"error": "not found"}, status=404)

    def _stream(self, query: dict) -> None:
        symbols = (query.get("symbol") or ["EURUSD_otc"])[0].split(",")
        state = self.state
        with state.lock:
            state.streams_opened += 1
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            payload = json.dumps({"symbols": symbols})
            self.wfile.write(f"event: connected\ndata: {payload}\n\n".encode())
            self.wfile.flush()
            sent = 0
            while True:
                ticks = state.next_ticks(3)
                for ts, price in ticks:
                    data = json.dumps({"price": price, "symbol": symbols[0], "time": ts})
                    self.wfile.write(f"event: tick\ndata: {data}\n\n".encode())
                    self.wfile.flush()
                    sent += 1
                    state.ticks_served += 1
                    if state.drop_after_ticks and sent >= state.drop_after_ticks:
                        # abrupt drop -> the client must reconnect
                        self.close_connection = True
                        return
                # keep-alive comment every 20 seconds in the real API
                self.wfile.write(b": keep-alive\n\n")
                self.wfile.flush()
                time.sleep(0.05)
        except (BrokenPipeError, ConnectionResetError):
            return


class MockOTChartsServer:
    """Context manager around the mock server."""

    def __init__(self, drop_after_ticks: int = 0, host: str = "127.0.0.1", port: int = 0) -> None:
        self.state = MockState()
        self.state.drop_after_ticks = drop_after_ticks
        self._server = ThreadingHTTPServer((host, port), _Handler)
        self._server.state = self.state  # type: ignore[attr-defined]
        self._server.daemon_threads = True
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> "MockOTChartsServer":
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> "MockOTChartsServer":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()
