import httpx
import pytest

from otcbot.otcfeed import OtcfeedClient, OtcfeedDailyLimitError, OtcfeedAuthError


def _resp(status, body):
    return httpx.Response(status, text=body, request=httpx.Request("GET", "https://otcfeed.com/v1/candles"))


def test_free_plan_charts_a_day_is_daily_limit():
    body = "Free plan: 5 charts a day. Today you opened: AUD/USD (OTC), AAPL (OTC)."
    with pytest.raises(OtcfeedDailyLimitError):
        OtcfeedClient._decode(_resp(403, body))


def test_daily_chart_limit_is_daily_limit():
    with pytest.raises(OtcfeedDailyLimitError):
        OtcfeedClient._decode(_resp(403, "daily chart limit reached"))


def test_real_auth_error_still_auth_error():
    with pytest.raises(OtcfeedAuthError):
        OtcfeedClient._decode(_resp(403, "invalid api key"))
