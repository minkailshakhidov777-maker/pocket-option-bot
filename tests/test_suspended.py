"""Тариф без доступа к API (HTTP 402) распознаётся отдельной ошибкой."""

import httpx
import pytest

from otcbot.otcharts import OtChartsClient, OtChartsSuspendedError


@pytest.mark.asyncio
async def test_402_raises_suspended_error():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(402, json={"error": "free API tier is paused"})

    transport = httpx.MockTransport(handler)
    async with OtChartsClient("otc_live_x", base_url="https://otcharts.com") as client:
        client._client = httpx.AsyncClient(transport=transport, base_url="https://otcharts.com")
        with pytest.raises(OtChartsSuspendedError):
            await client.fetch_candles("EURUSD_otc", tf=60, limit=10, venue="otc")


@pytest.mark.asyncio
async def test_402_on_usage_raises_suspended_error():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(402, json={"error": "free API tier is paused"})

    transport = httpx.MockTransport(handler)
    async with OtChartsClient("otc_live_x", base_url="https://otcharts.com") as client:
        client._client = httpx.AsyncClient(transport=transport, base_url="https://otcharts.com")
        with pytest.raises(OtChartsSuspendedError):
            await client.fetch_usage()
