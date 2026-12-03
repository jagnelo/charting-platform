from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.models.asset_class import AssetClass, InstrumentType
from app.models.exchange import Exchange
from app.models.instrument import Instrument
from app.models.ohlcv import Timeframe
from app.services.bar_aggregation import aggregate_bars
from app.services.derived_timeframes import aggregate_d1_bars
from app.services.exchange_catalog import upsert_instrument_listing
from app.services.exchange_sessions import resolve_session_window
from app.services.ohlcv_coverage import (
    _xnys_holidays,
    instrument_coverage_calendar,
    missing_range_slices,
)
from app.services.screener_engine import _period_start
from app.services.us_equity_sessions import (
    session_code_for,
    session_windows,
    session_windows_between,
    session_windows_for_mics,
    trade_date_for,
)
from tests.unit.conftest import AsyncSessionAdapter


def _utc(*args) -> datetime:
    return datetime(*args, tzinfo=UTC)


def _by_code(mic: str, day: date):
    return {w.session_code: w for w in session_windows(mic, day)}


def test_regular_session_follows_dst_in_both_directions():
    # Spring forward is Sunday 2027-03-14: Friday is EST, Monday is EDT.
    assert _by_code("XNYS", date(2027, 3, 12))["regular"].opens_at == _utc(2027, 3, 12, 14, 30)
    assert _by_code("XNYS", date(2027, 3, 15))["regular"].opens_at == _utc(2027, 3, 15, 13, 30)
    # Fall back is Sunday 2026-11-01: Friday EDT, Monday EST.
    assert _by_code("XNYS", date(2026, 10, 30))["regular"].closes_at == _utc(2026, 10, 30, 20)
    assert _by_code("XNYS", date(2026, 11, 2))["regular"].closes_at == _utc(2026, 11, 2, 21)


def test_sunday_overnight_belongs_to_monday_after_effective_date():
    windows = _by_code("XNAS", date(2026, 12, 7))
    assert list(windows) == ["overnight", "pre", "regular", "post"]
    assert windows["overnight"].opens_at == _utc(2026, 12, 7, 2)  # Sun 21:00 EST
    assert windows["overnight"].closes_at == _utc(2026, 12, 7, 9)  # Mon 04:00 EST
    assert windows["pre"].opens_at == windows["overnight"].closes_at
    assert windows["post"].closes_at == _utc(2026, 12, 8, 1)  # 20:00 EST
    # Tuesday's overnight opens Monday evening.
    assert _by_code("XNAS", date(2026, 12, 8))["overnight"].opens_at == _utc(2026, 12, 8, 2)


def test_overnight_dst_wall_clock_is_stable():
    # Monday 2027-03-15 (EDT): Sunday 21:00 EDT is 01:00Z Monday.
    window = _by_code("ARCX", date(2027, 3, 15))["overnight"]
    assert (window.opens_at, window.closes_at) == (_utc(2027, 3, 15, 1), _utc(2027, 3, 15, 8))


def test_no_overnight_before_effective_date_and_none_for_non_participants():
    assert "overnight" not in _by_code("XNAS", date(2026, 12, 4))
    assert "overnight" not in _by_code("XNAS", date(2026, 11, 27))
    for mic in ("XNYS", "IEXG", "BATS"):
        windows = _by_code(mic, date(2026, 12, 8))
        assert list(windows) == ["pre", "regular", "post"]
        assert windows["pre"].opens_at == _utc(2026, 12, 8, 9)
        assert windows["post"].closes_at == _utc(2026, 12, 9, 1)
    for mic in ("XNAS", "ARCX", "EDGX", "MEMX", "24EQ"):
        assert "overnight" in _by_code(mic, date(2026, 12, 8))


def test_holiday_has_no_sessions_and_no_overnight_into_it():
    assert date(2026, 11, 26) in _xnys_holidays(2026)  # Thanksgiving 2026
    assert session_windows("XNAS", date(2026, 11, 26)) == []
    # After the effective date: Thanksgiving 2027 is Thursday 2027-11-25.
    assert session_windows("XNAS", date(2027, 11, 25)) == []
    # The Wednesday-evening overnight would be attributed to the holiday.
    between = session_windows_between(["XNAS"], _utc(2027, 11, 24, 23), _utc(2027, 11, 25, 23))
    assert [w for w in between if w.session_code == "overnight"] == []
    # Friday's overnight (opens Thursday 21:00 EST) still exists; the day is early-close.
    friday = _by_code("XNAS", date(2027, 11, 26))
    assert friday["overnight"].opens_at == _utc(2027, 11, 26, 2)
    # Monday holiday: Sunday-evening overnight does not open.
    assert session_windows("XNAS", date(2027, 1, 18)) == []  # MLK day


def test_early_close_shortens_regular_and_post():
    windows = _by_code("XNAS", date(2026, 11, 27))  # day after Thanksgiving
    assert windows["regular"].closes_at == _utc(2026, 11, 27, 18)  # 13:00 EST
    assert windows["post"].opens_at == _utc(2026, 11, 27, 18)
    assert windows["post"].closes_at == _utc(2026, 11, 27, 22)  # 17:00 EST
    assert windows["pre"].opens_at == _utc(2026, 11, 27, 9)


def test_trade_date_rolls_at_20_et():
    assert trade_date_for(_utc(2026, 12, 7, 2)) == date(2026, 12, 7)  # Sun 21:00 ET
    assert trade_date_for(_utc(2026, 12, 8, 0, 59)) == date(2026, 12, 7)  # Mon 19:59 ET
    assert trade_date_for(_utc(2026, 12, 8, 1)) == date(2026, 12, 8)  # Mon 20:00 ET
    assert trade_date_for(_utc(2026, 12, 12, 1)) == date(2026, 12, 14)  # Fri 20:00 ET -> Mon
    assert trade_date_for(datetime(2026, 12, 9, 12)) == date(2026, 12, 9)  # naive = UTC


def test_session_code_for_covers_pause_and_week_boundaries():
    assert session_code_for("XNAS", _utc(2026, 12, 7, 2)) == "overnight"
    assert session_code_for("XNAS", _utc(2026, 12, 7, 9)) == "pre"
    assert session_code_for("XNAS", _utc(2026, 12, 7, 14, 30)) == "regular"
    assert session_code_for("XNAS", _utc(2026, 12, 7, 22)) == "post"
    assert session_code_for("XNAS", _utc(2026, 12, 8, 1, 30)) is None  # 20:30 ET pause
    assert session_code_for("XNAS", _utc(2026, 12, 8, 2)) == "overnight"
    assert session_code_for("XNYS", _utc(2026, 12, 8, 2)) is None
    assert session_code_for("XNAS", _utc(2026, 12, 12, 2)) is None  # Fri night: week closed
    assert session_code_for("XNAS", _utc(2026, 12, 5, 15)) is None  # Saturday


def test_union_of_venues_and_range_query():
    union = {
        w.session_code: w for w in session_windows_for_mics(["XNYS", "ARCX"], date(2026, 12, 8))
    }
    assert set(union) == {"overnight", "pre", "regular", "post"}
    found = session_windows_between(["XNAS"], _utc(2026, 12, 7, 0), _utc(2026, 12, 7, 12))
    assert [w.session_code for w in found] == ["overnight", "pre"]
    assert session_windows_between([], _utc(2026, 12, 7), _utc(2026, 12, 8)) == []


@pytest.mark.asyncio
async def test_seeded_rules_resolve_pre_post_overnight(db, instrument):
    async_db = AsyncSessionAdapter(db)
    await upsert_instrument_listing(async_db, instrument, instrument.symbol, exchange_code="NASDAQ")
    await upsert_instrument_listing(async_db, instrument, "X", exchange_code="NYSE")
    nas = db.execute(select(Exchange).where(Exchange.mic == "XNAS")).scalar_one()
    nys = db.execute(select(Exchange).where(Exchange.mic == "XNYS")).scalar_one()

    regular = await resolve_session_window(async_db, nas.id, date(2026, 12, 8))
    assert (regular.opens_at, regular.closes_at) == (
        _utc(2026, 12, 8, 14, 30),
        _utc(2026, 12, 8, 21),
    )

    sunday = await resolve_session_window(
        async_db, nas.id, date(2026, 12, 6), session_code="overnight"
    )
    assert (sunday.opens_at, sunday.closes_at) == (_utc(2026, 12, 7, 2), _utc(2026, 12, 7, 9))
    assert sunday.trade_date == date(2026, 12, 7)
    # Friday evening, before valid_from, and into a holiday are all closed.
    assert (
        await resolve_session_window(async_db, nas.id, date(2026, 12, 11), session_code="overnight")
        is None
    )
    assert (
        await resolve_session_window(async_db, nas.id, date(2026, 11, 29), session_code="overnight")
        is None
    )
    assert (
        await resolve_session_window(async_db, nas.id, date(2027, 11, 24), session_code="overnight")
        is None
    )
    assert (
        await resolve_session_window(async_db, nys.id, date(2026, 12, 6), session_code="overnight")
        is None
    )

    pre = await resolve_session_window(async_db, nys.id, date(2026, 12, 8), session_code="pre")
    assert (pre.opens_at, pre.closes_at) == (_utc(2026, 12, 8, 9), _utc(2026, 12, 8, 14, 30))
    early_post = await resolve_session_window(
        async_db, nys.id, date(2026, 11, 27), session_code="post"
    )
    assert (early_post.opens_at, early_post.closes_at) == (
        _utc(2026, 11, 27, 18),
        _utc(2026, 11, 27, 22),
    )
    assert (
        await resolve_session_window(async_db, nys.id, date(2026, 11, 26), session_code="post")
        is None
    )


def _bar(ts: datetime, price: float = 10.0, session: str = "regular"):
    return SimpleNamespace(
        ts=ts,
        open=price,
        high=price + 1,
        low=price - 1,
        close=price,
        volume=1,
        session=session,
        is_adjusted=False,
    )


def test_intraday_to_daily_bucketing_uses_trade_date_for_equities_only():
    sunday_night = _bar(_utc(2026, 12, 7, 2))  # Sun 21:00 ET
    monday_noon = _bar(_utc(2026, 12, 7, 17))
    monday_after_roll = _bar(_utc(2026, 12, 8, 1, 30))  # Mon 20:30 ET -> Tuesday
    bars = [sunday_night, monday_noon, monday_after_roll]

    equity = aggregate_bars(bars, Timeframe.D1, calendar="XNYS")
    assert [row["ts"] for row in equity] == [_utc(2026, 12, 7), _utc(2026, 12, 8)]
    assert equity[0]["provenance"]["derived_from"] == 2
    weekly = aggregate_bars(bars, Timeframe.W1, calendar="XNYS")
    assert [row["ts"] for row in weekly] == [_utc(2026, 12, 7)]  # Monday's week

    crypto = aggregate_bars(bars, Timeframe.D1)
    assert [row["ts"] for row in crypto] == [_utc(2026, 12, 7), _utc(2026, 12, 8)]
    # UTC bucketing puts the Sunday-night bar on Monday 2026-12-07 only by coincidence of
    # the UTC date; a Saturday-evening ET bar shows the difference.
    saturday_evening = _bar(_utc(2026, 12, 6, 2))  # Fri 21:00 ET, week closed
    assert aggregate_bars([saturday_evening], Timeframe.W1)[0]["ts"] == _utc(2026, 11, 30)
    assert aggregate_bars([saturday_evening], Timeframe.W1, calendar="XNYS")[0]["ts"] == _utc(
        2026, 12, 7
    )
    # Intraday buckets and the session key are untouched.
    h4 = aggregate_bars(
        [_bar(_utc(2026, 12, 7, 2), session="overnight")], Timeframe.H4, calendar="XNYS"
    )
    assert h4[0]["session"] == "overnight"


def test_w1_period_keys_follow_trade_date_for_equity_calendar():
    class Bar:
        def __init__(self, ts):
            self.ts, self.open, self.high, self.low, self.close = ts, 1, 2, 0.5, 1.5
            self.volume, self.vwap = 10, None

    # Friday 21:00 ET (Saturday UTC) belongs to the next trade week for equities.
    bars = [Bar(_utc(2026, 12, 4, 21)), Bar(_utc(2026, 12, 6, 2))]
    assert len(aggregate_d1_bars(bars, Timeframe.W1)) == 1  # UTC: both ISO week 49
    assert len(aggregate_d1_bars(bars, Timeframe.W1, calendar="XNYS")) == 2
    # Canonical UTC-midnight D1 labels keep their own date.
    labelled = [Bar(_utc(2026, 12, 7)), Bar(_utc(2026, 12, 8))]
    rows = aggregate_d1_bars(labelled, Timeframe.W1, calendar="XNYS")
    assert len(rows) == 1 and rows[0]["period_key"] == (2026, 50)


def test_screener_period_start_uses_trade_date_for_equities(monkeypatch):
    import app.services.screener_engine as engine

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 7, 2, 30, tzinfo=UTC)  # Sun 21:30 ET

    monkeypatch.setattr(engine, "datetime", FrozenDatetime)
    assert _period_start("MTD") == _utc(2026, 12, 1)
    assert _period_start("YTD", trade_date_calendar=True) == _utc(2026, 1, 1)
    assert _period_start("1D", trade_date_calendar=True) == _utc(2026, 12, 6)  # Mon-1d
    assert _period_start("1D") == _utc(2026, 12, 6)
    monkeypatch.setattr(
        engine,
        "datetime",
        type("F", (datetime,), {"now": classmethod(lambda c, tz=None: _utc(2026, 12, 6, 2, 30))}),
    )
    # Sat 21:30 ET: UTC date is Sunday 12-06; trade date is Monday 12-07.
    assert _period_start("1D") == _utc(2026, 12, 5)
    assert _period_start("1D", trade_date_calendar=True) == _utc(2026, 12, 6)


def _regular_bars(day: date, *, start=time(14, 30), count=79, minutes=5):
    base = datetime.combine(day, start, tzinfo=UTC)
    return [SimpleNamespace(ts=base + timedelta(minutes=minutes * i)) for i in range(count)]


def test_extended_hours_bars_are_tolerated_and_never_expected():
    start, end = _utc(2026, 12, 8, 9), _utc(2026, 12, 8, 21)  # 04:00-16:00 ET
    regular = _regular_bars(date(2026, 12, 8))  # 14:30Z-21:00Z
    assert (
        missing_range_slices(regular, Timeframe.M5, _utc(2026, 12, 8, 14, 30), end, calendar="XNYS")
        == []
    )
    # Thin pre-market bars exist but premarket gaps are not flagged missing.
    thin_pre = [
        SimpleNamespace(ts=_utc(2026, 12, 8, 9, 5)),
        SimpleNamespace(ts=_utc(2026, 12, 8, 12, 0)),
    ]
    assert missing_range_slices(thin_pre + regular, Timeframe.M5, start, end, calendar="XNYS") == []
    # Regular-session gaps are still detected.
    gapped = [b for b in regular if not (_utc(2026, 12, 8, 16) <= b.ts < _utc(2026, 12, 8, 18))]
    slices = missing_range_slices(gapped + thin_pre, Timeframe.M5, start, end, calendar="XNYS")
    assert slices and all(
        _utc(2026, 12, 8, 14, 30) <= a and b <= _utc(2026, 12, 8, 21) for a, b in slices
    )
    # Overnight bars (previous evening) are tolerated as well.
    overnight = [
        SimpleNamespace(ts=_utc(2026, 12, 8, 3, 0)),
        SimpleNamespace(ts=_utc(2026, 12, 8, 7, 0)),
    ]
    assert (
        missing_range_slices(
            overnight + regular, Timeframe.M5, _utc(2026, 12, 8, 2), end, calendar="XNYS"
        )
        == []
    )


@pytest.mark.asyncio
async def test_usd_crypto_and_fx_do_not_get_xnys(db, asset_class, instrument_type, instrument):
    async_db = AsyncSessionAdapter(db)
    crypto_class = AssetClass(name="Cryptocurrency", description="x")
    fx_class = AssetClass(name="Currency", description="x")
    db.add_all([crypto_class, fx_class])
    db.flush()
    crypto_type = InstrumentType(name="Crypto Spot", asset_class_id=crypto_class.id)
    fx_type = InstrumentType(name="Forex Pair", asset_class_id=fx_class.id)
    db.add_all([crypto_type, fx_type])
    db.flush()
    btc = Instrument(
        symbol="BTC-USD",
        name="Bitcoin",
        currency="USD",
        instrument_type_id=crypto_type.id,
        is_active=True,
    )
    eur = Instrument(
        symbol="EURUSD",
        name="EURUSD",
        currency="USD",
        instrument_type_id=fx_type.id,
        is_active=True,
    )
    db.add_all([btc, eur])
    db.flush()
    assert await instrument_coverage_calendar(async_db, btc) is None
    assert await instrument_coverage_calendar(async_db, eur) is None
    # Equity-like USD instruments keep the legacy fallback.
    assert await instrument_coverage_calendar(async_db, instrument) == "XNYS"
    await upsert_instrument_listing(
        async_db, instrument, "AAPL", exchange_code="NASDAQ", is_primary=True
    )
    db.refresh(instrument)
    assert await instrument_coverage_calendar(async_db, instrument) == "XNYS"


@pytest.mark.asyncio
async def test_maintenance_end_treats_overnight_as_venue_open_but_daily_waits_for_close(
    db, instrument
):
    from app.tasks.data_tasks import _maintenance_history_end_at

    async_db = AsyncSessionAdapter(db)
    await upsert_instrument_listing(async_db, instrument, instrument.symbol, exchange_code="NASDAQ")
    await upsert_instrument_listing(async_db, instrument, "X", exchange_code="NYSE")
    nas = db.execute(select(Exchange).where(Exchange.mic == "XNAS")).scalar_one()
    nys = db.execute(select(Exchange).where(Exchange.mic == "XNYS")).scalar_one()
    observed = _utc(2026, 12, 7, 2, 32)  # Sunday 21:32 ET, overnight session open

    async def end_for(exchange, timeframe):
        return await _maintenance_history_end_at(
            async_db,
            instrument_ids={instrument.id},
            timeframe=timeframe,
            observed_at=observed,
            primary_exchange_ids={instrument.id: {exchange.id}},
        )

    assert await end_for(nas, Timeframe.M5) == _utc(2026, 12, 7, 2, 25)
    # NYSE main has no overnight window: falls back to the last completed session close.
    assert await end_for(nys, Timeframe.M5) == _utc(2026, 12, 4, 21)
    # Daily work only advances after a regular close, overnight or not.
    assert await end_for(nas, Timeframe.D1) == _utc(2026, 12, 4, 21)
