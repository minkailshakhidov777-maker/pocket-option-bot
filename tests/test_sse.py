"""Tests for the SSE parser and the stream client (against a local mock)."""

from __future__ import annotations

import asyncio

import pytest

from otcbot.mock_server import MockOTChartsServer
from otcbot.otcharts import SSEParser, OtChartsClient, OtChartsError


def test_parser_reads_event_and_data():
    parser = SSEParser()
    events = parser.feed("event: tick\ndata: {\"price\":1.1,\"symbol\":\"EURUSD_otc\",\"time\":100}\n\n")
    assert len(events) == 1
    ev = events[0]
    assert ev.event == "tick"
    assert ev.data["price"] == 1.1
    assert ev.data["symbol"] == "EURUSD_otc"
    assert ev.data["time"] == 100


def test_parser_handles_keep_alive_comments():
    parser = SSEParser()
    events = parser.feed(": keep-alive\n\n")
    assert events == []
    assert parser.comments == 1


def test_parser_handles_multiple_events_and_crlf():
    parser = SSEParser()
    chunk = (
        "event: connected\r\ndata: {\"symbols\":[\"EURUSD_otc\"]}\r\n\r\n"
        "event: tick\r\ndata: {\"price\":1.2}\r\n\r\n"
    )
    events = parser.feed(chunk)
    assert [e.event for e in events] == ["connected", "tick"]
    assert events[0].data["symbols"] == ["EURUSD_otc"]


def test_parser_handles_dropped_and_replaced():
    parser = SSEParser()
    events = parser.feed(
        'event: dropped\ndata: {"dropped":["USDPKR_otc"],"carried":49,"reason":"not in catalogue"}\n\n'
        'event: replaced\ndata: {"reason":"a newer stream took this one\'s place"}\n\n'
    )
    assert events[0].event == "dropped"
    assert events[0].data["dropped"] == ["USDPKR_otc"]
    assert events[1].event == "replaced"
    assert "newer stream" in events[1].data["reason"]


def test_parser_multiline_data():
    parser = SSEParser()
    events = parser.feed("event: closed\ndata: {\"closed\":\ndata: [\"EURUSD_otc\"],\"reason\":\"x\"}\n\n")
    assert events[0].data["closed"] == ["EURUSD_otc"]


def test_parser_survives_broken_json():
    parser = SSEParser()
    events = parser.feed("event: tick\ndata: not-json\n\n")
    assert events[0].data["raw"] == "not-json"


@pytest.mark.asyncio
async def test_stream_against_mock_server():
    with MockOTChartsServer() as server:
        async with OtChartsClient("test-key", base_url=server.base_url, timeout=10) as client:
            events = []
            async for event in client.stream(["EURUSD_otc"], max_events=5):
                events.append(event)
    assert events[0].event == "connected"
    assert events[0].data["symbols"] == ["EURUSD_otc"]
    ticks = [e for e in events if e.event == "tick"]
    assert len(ticks) >= 1
    assert "price" in ticks[0].data
    assert "time" in ticks[0].data


@pytest.mark.asyncio
async def test_stream_reconnects_after_drop():
    with MockOTChartsServer(drop_after_ticks=2) as server:
        reconnects = []

        def on_reconnect(attempt, delay, error):
            reconnects.append((attempt, delay, error))

        async with OtChartsClient("test-key", base_url=server.base_url, timeout=10) as client:
            ticks = 0
            async def run():
                nonlocal ticks
                async for event in client.stream_with_reconnect(
                    ["EURUSD_otc"], on_reconnect=on_reconnect
                ):
                    if event.event == "tick":
                        ticks += 1
                    if len(reconnects) >= 1 and ticks >= 6:
                        break

            task = asyncio.create_task(run())
            await asyncio.wait_for(task, timeout=30)
    assert len(reconnects) >= 1
    assert ticks >= 5


@pytest.mark.asyncio
async def test_stream_unknown_path_raises_otcharts_error():
    with MockOTChartsServer() as server:
        async with OtChartsClient("test-key", base_url=server.base_url, timeout=10) as client:
            client.base_url = server.base_url + "/nope"
            with pytest.raises(OtChartsError):
                async for _ in client.stream(["EURUSD_otc"], max_events=1):
                    pass
