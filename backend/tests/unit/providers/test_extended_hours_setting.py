from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from app.config import settings
from app.models.ohlcv import Timeframe
from app.providers import yfinance as yf_module
from app.providers.yfinance import YFinanceProvider


class _Ticker:
    calls: list[dict] = []

    def __init__(self, symbol):
        self.symbol = symbol

    def history(self, **kwargs):
        _Ticker.calls.append(kwargs)
        return pd.DataFrame()


@pytest.mark.parametrize(
    ("enabled", "timeframe", "expected"),
    [
        (True, Timeframe.M5, True),
        (True, Timeframe.H1, True),
        (True, Timeframe.D1, False),
        (True, Timeframe.W1, False),
        (False, Timeframe.M5, False),
    ],
)
def test_yfinance_prepost_follows_setting_for_intraday_only(
    monkeypatch, enabled, timeframe, expected
):
    _Ticker.calls = []
    monkeypatch.setattr(yf_module.yf, "Ticker", _Ticker)
    monkeypatch.setattr(settings, "US_EQUITY_INTRADAY_EXTENDED_HOURS", enabled)
    start = datetime(2026, 12, 1, tzinfo=UTC)
    YFinanceProvider().fetch_ohlcv("AAPL", timeframe, start, start + timedelta(days=2))
    assert _Ticker.calls[0]["prepost"] is expected


def test_extended_hours_setting_defaults_on():
    assert type(settings).model_fields["US_EQUITY_INTRADAY_EXTENDED_HOURS"].default is True
