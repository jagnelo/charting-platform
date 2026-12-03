"""Alpaca historical bars use SIP outside the free-tier delay window, IEX inside it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import httpx

from app.models.ohlcv import Timeframe
from app.providers.alpaca import AlpacaProvider, estimate_ohlcv_request_count


def _settings(configured, *, feed="sip"):
    configured.ALPACA_API_KEY = "key"
    configured.ALPACA_SECRET_KEY = "secret"
    configured.ALPACA_DATA_FEED = feed
    configured.ALPACA_REALTIME_FEED = "iex"
    configured.ALPACA_SIP_DELAY_SECONDS = 900


def _response(ts: str, status: int = 200, message: str | None = None):
    response = MagicMock()
    response.status_code = status
    response.headers = {}
    if message is not None:
        response.json.return_value = {"message": message}
        response.raise_for_status.side_effect = httpx.HTTPStatusError(
            "denied", request=MagicMock(), response=response
        )
    else:
        response.json.return_value = {
            "bars": {"AAPL": [{"t": ts, "o": 1, "h": 2, "l": 1, "c": 2, "v": 10}]},
            "next_page_token": None,
        }
        response.raise_for_status.return_value = None
    return response


def _fetch(responses, start, end, *, feed="sip", timeframe=Timeframe.D1):
    with (
        patch("app.providers.alpaca.settings") as configured,
        patch("app.providers.alpaca.httpx.get", side_effect=responses) as get,
    ):
        _settings(configured, feed=feed)
        bars = AlpacaProvider().fetch_ohlcv("AAPL", timeframe, start, end)
    return bars, get


def test_old_range_uses_sip_and_records_feed():
    end = datetime.now(UTC) - timedelta(days=2)
    bars, get = _fetch([_response("2024-01-02T05:00:00Z")], end - timedelta(days=30), end)
    assert get.call_count == 1
    assert get.call_args.kwargs["params"]["feed"] == "sip"
    assert bars[0].provenance["feed"] == "sip"


def test_range_inside_delay_window_uses_iex():
    now = datetime.now(UTC)
    bars, get = _fetch(
        [_response("2024-01-02T05:00:00Z")], now - timedelta(minutes=5), now, timeframe=Timeframe.M1
    )
    assert get.call_count == 1
    assert get.call_args.kwargs["params"]["feed"] == "iex"
    assert bars[0].provenance["feed"] == "iex"


def test_range_crossing_delay_window_splits_sip_then_iex_tail():
    now = datetime.now(UTC)
    bars, get = _fetch(
        [_response("2024-01-02T05:00:00Z"), _response("2024-01-03T05:00:00Z")],
        now - timedelta(days=10),
        now,
    )
    feeds = [call.kwargs["params"]["feed"] for call in get.call_args_list]
    assert feeds == ["sip", "iex"]
    sip_end = get.call_args_list[0].kwargs["params"]["end"]
    assert datetime.fromisoformat(sip_end.replace("Z", "+00:00")) <= now - timedelta(seconds=900)
    assert [bar.provenance["feed"] for bar in bars] == ["sip", "iex"]


def test_recent_sip_403_falls_back_to_iex():
    end = datetime.now(UTC) - timedelta(days=1)
    denied = _response(
        "", status=403, message="subscription does not permit querying recent SIP data"
    )
    bars, get = _fetch([denied, _response("2024-01-02T05:00:00Z")], end - timedelta(days=5), end)
    assert [c.kwargs["params"]["feed"] for c in get.call_args_list] == ["sip", "iex"]
    assert bars[0].provenance["feed"] == "iex"


def test_iex_opt_out_never_requests_sip():
    now = datetime.now(UTC)
    _bars, get = _fetch(
        [_response("2024-01-02T05:00:00Z")], now - timedelta(days=10), now, feed="iex"
    )
    assert get.call_count == 1
    assert get.call_args.kwargs["params"]["feed"] == "iex"


def test_latest_price_uses_realtime_feed():
    response = MagicMock()
    response.status_code = 200
    response.headers = {}
    response.json.return_value = {"bars": {"AAPL": {"c": 12.5}}}
    response.raise_for_status.return_value = None
    with (
        patch("app.providers.alpaca.settings") as configured,
        patch("app.providers.alpaca.httpx.get", return_value=response) as get,
    ):
        _settings(configured, feed="sip")
        assert AlpacaProvider().get_current_price("AAPL") == 12.5
    assert get.call_args.kwargs["params"]["feed"] == "iex"


def test_estimator_reserves_tail_request_only_when_range_reaches_delay_window():
    now = datetime.now(UTC)
    with patch("app.providers.alpaca.settings") as configured:
        _settings(configured, feed="sip")
        crossing = estimate_ohlcv_request_count(Timeframe.D1, now - timedelta(days=10), now)
        old = estimate_ohlcv_request_count(
            Timeframe.D1, now - timedelta(days=20), now - timedelta(days=10)
        )
    assert crossing == 2
    assert old == 1
