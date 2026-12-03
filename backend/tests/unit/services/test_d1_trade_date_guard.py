"""Daily bars labelled with a 23/5 session start are re-labelled to the trade date."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app.models.ohlcv import OHLCVBar, Timeframe
from app.services.market_data import normalize_d1_trade_dates
from app.services.ohlcv_coverage import normalize_d1_trade_date_ts

NY = ZoneInfo("America/New_York")


def _ny(*args):
    return datetime(*args, tzinfo=NY).astimezone(UTC)


def test_sunday_2100_et_label_becomes_monday_midnight():
    assert normalize_d1_trade_date_ts(_ny(2026, 12, 6, 21)) == _ny(2026, 12, 7, 0)


def test_midnight_to_1959_labels_are_unchanged():
    for hour, minute in ((0, 0), (5, 0), (13, 0), (19, 59)):
        ts = _ny(2026, 12, 2, hour, minute)
        assert normalize_d1_trade_date_ts(ts) == ts


def test_2000_boundary_rolls_to_next_date():
    assert normalize_d1_trade_date_ts(_ny(2026, 12, 2, 20)) == _ny(2026, 12, 3, 0)


def test_dst_boundaries_use_local_new_york_time():
    # Spring forward 2026-03-08: Saturday 21:00 EST label -> Sunday date midnight (EST).
    assert normalize_d1_trade_date_ts(_ny(2026, 3, 7, 21)) == datetime(2026, 3, 8, 5, tzinfo=UTC)
    # Friday 21:00 EST before the change -> Saturday midnight EST.
    # Sunday 21:00 EDT (after change) -> Monday midnight EDT = 04:00Z.
    assert normalize_d1_trade_date_ts(_ny(2026, 3, 8, 21)) == datetime(2026, 3, 9, 4, tzinfo=UTC)
    # Fall back 2026-11-01: Saturday 21:00 EDT -> Sunday midnight EDT = 04:00Z;
    # Sunday 21:00 EST -> Monday midnight EST = 05:00Z.
    assert normalize_d1_trade_date_ts(_ny(2026, 10, 31, 21)) == datetime(2026, 11, 1, 4, tzinfo=UTC)
    assert normalize_d1_trade_date_ts(_ny(2026, 11, 1, 21)) == datetime(2026, 11, 2, 5, tzinfo=UTC)


def _bar(ts, timeframe=Timeframe.D1):
    return OHLCVBar(timeframe=timeframe, ts=ts, open=1, high=1, low=1, close=1)


def test_ingestion_guard_relabels_only_xnys_d1_and_warns_once(caplog):
    instrument = SimpleNamespace(symbol="AAPL")
    sunday, tuesday = _bar(_ny(2026, 12, 6, 21)), _bar(_ny(2026, 12, 8, 0))
    sunday2 = _bar(_ny(2026, 12, 13, 21))
    hourly = _bar(_ny(2026, 12, 6, 21), Timeframe.H1)
    with (
        patch("app.services.market_data._coverage_calendar", return_value="XNYS"),
        caplog.at_level("WARNING"),
    ):
        changed = normalize_d1_trade_dates(
            instrument, [sunday, tuesday, sunday2, hourly], provider_name="massive"
        )
    assert changed == 2
    assert sunday.ts == _ny(2026, 12, 7, 0)
    assert sunday2.ts == _ny(2026, 12, 14, 0)
    assert tuesday.ts == _ny(2026, 12, 8, 0)
    assert hourly.ts == _ny(2026, 12, 6, 21)
    warnings = [r for r in caplog.records if "Re-labelled" in r.getMessage()]
    assert len(warnings) == 1
    assert "massive" in warnings[0].getMessage()


def test_ingestion_guard_ignores_non_xnys_instruments():
    bar = _bar(_ny(2026, 12, 6, 21))
    with patch("app.services.market_data._coverage_calendar", return_value=None):
        assert normalize_d1_trade_dates(SimpleNamespace(symbol="BTC"), [bar]) == 0
    assert bar.ts == _ny(2026, 12, 6, 21)


class _Db:
    def __init__(self, mics):
        self.mics = mics
        self.calls = 0

    async def execute(self, _stmt):
        self.calls += 1
        mics = self.mics
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: mics))


def _unloaded_instrument():
    from app.models.instrument import Instrument

    instrument = Instrument(id=7, symbol="AAPL")
    from sqlalchemy import inspect

    assert "listings" in inspect(instrument).unloaded
    return instrument


async def test_unloaded_listings_resolve_calendar_by_one_select_and_relabel():
    from app.services.market_data import _resolve_coverage_calendar

    db, instrument = _Db(["XNAS"]), _unloaded_instrument()
    calendar = await _resolve_coverage_calendar(db, instrument)
    assert calendar == "XNYS" and db.calls == 1
    bar = _bar(_ny(2026, 12, 6, 21))
    normalize_d1_trade_dates(instrument, [bar], calendar=calendar)
    assert bar.ts == _ny(2026, 12, 7, 0)


async def test_unloaded_crypto_instrument_is_never_shifted():
    from app.services.market_data import _resolve_coverage_calendar

    for mics in ([], ["XCRY"], ["XNAS", "XLON"]):
        db, instrument = _Db(mics), _unloaded_instrument()
        calendar = await _resolve_coverage_calendar(db, instrument)
        assert calendar is None
        # 00:00 UTC is 20:00 EDT: it would be shifted if treated as XNYS.
        bar = _bar(datetime(2026, 6, 2, 0, tzinfo=UTC))
        normalize_d1_trade_dates(instrument, [bar], calendar=calendar)
        assert bar.ts == datetime(2026, 6, 2, 0, tzinfo=UTC)
