"""US cash-equity session model: overnight, pre-market, regular and post-market.

Times are America/New_York wall-clock times converted with ``zoneinfo`` so DST
transitions are handled by the tz database, never by fixed UTC offsets.

Model (effective Sunday 2026-12-06 21:00 ET for the participating venues):

* overnight 21:00-04:00 ET, Sunday to Thursday evenings, attributed to the
  NEXT trade date (Sunday 21:00 -> Monday);
* pre-market 04:00-09:30, regular 09:30-16:00, post-market 16:00-20:00;
* pause 20:00-21:00; the week runs Sunday 21:00 ET to Friday 20:00 ET;
* early-close days (13:00 regular close) end post-market at 17:00;
* the trade date rolls at 20:00 ET (FINRA/CAT convention).

Overnight sessions only exist for a trade date that is itself a trading day
(Mon-Fri, not a holiday) and on/after ``OVERNIGHT_EFFECTIVE_TRADE_DATE``. The
evening a session opens may itself be a holiday evening (for example the
Thursday-evening overnight into the day after Thanksgiving still opens): the
attribution is to the trade date, which is what the venue rules key on.
Venues outside ``OVERNIGHT_MICS`` (for example NYSE main, IEX, Cboe BZX) keep
04:00-20:00 and never have an overnight window. Daily bars stay regular-session
OHLC by convention; this module only describes when sessions are open.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from typing import Literal
from zoneinfo import ZoneInfo

_XNYS_TZ = ZoneInfo("America/New_York")
_XNYS_AD_HOC_CLOSURES = {
    # NYSE closed on Jan 9, 2025 for the National Day of Mourning.
    2025: {date(2025, 1, 9)},
}

SessionCode = Literal["overnight", "pre", "regular", "post"]
SESSION_CODES: tuple[SessionCode, ...] = ("overnight", "pre", "regular", "post")

# Trade date of the first overnight session (opens Sunday 2026-12-06 21:00 ET).
OVERNIGHT_EFFECTIVE_TRADE_DATE = date(2026, 12, 7)
OVERNIGHT_FIRST_OPEN_DATE = date(2026, 12, 6)

# Nasdaq (XNAS), NYSE Arca (ARCX), Cboe EDGX, MEMX and 24X.
OVERNIGHT_MICS = frozenset({"XNAS", "ARCX", "EDGX", "MEMX", "24EQ"})
# US cash-equity venues that run the 04:00-20:00 extended day.
EXTENDED_HOURS_MICS = OVERNIGHT_MICS | frozenset(
    {
        "XNYS",
        "XASE",
        "BATS",
        "BATY",
        "EDGA",
        "IEXG",
        "XCIS",
        "XBOS",
        "XPSX",
        "XCHI",
        "LTSE",
        "EPRL",
        "TXSE",
    }
)
# Default rule times (local America/New_York).
PRE_OPEN, REGULAR_OPEN, POST_CLOSE = time(4, 0), time(9, 30), time(20, 0)
REGULAR_CLOSE, EARLY_REGULAR_CLOSE, EARLY_POST_CLOSE = time(16, 0), time(13, 0), time(17, 0)
OVERNIGHT_OPEN, OVERNIGHT_CLOSE = time(21, 0), time(4, 0)
TRADE_DATE_ROLL = time(20, 0)


def _observed_fixed_holiday(year: int, month: int, day: int) -> date:
    holiday = date(year, month, day)
    if holiday.weekday() == 5:  # Saturday -> Friday
        return holiday - timedelta(days=1)
    if holiday.weekday() == 6:  # Sunday -> Monday
        return holiday + timedelta(days=1)
    return holiday


def _observed_new_year(year: int) -> date:
    """NYSE does not observe a Saturday Jan 1 closure on the prior Friday."""

    new_year = date(year, 1, 1)
    return new_year + timedelta(days=1) if new_year.weekday() == 6 else new_year


def _easter_sunday(year: int) -> date:
    """Anonymous Gregorian computus, sufficient for Good Friday."""
    century, remainder = divmod(year, 100)
    moon = (
        19 * (year % 19) + century - century // 4 - (century - (century + 8) // 25 + 1) // 3 + 15
    ) % 30
    weekday = (32 + 2 * (century % 4) + 2 * (remainder // 4) - moon - remainder % 4) % 7
    adjustment = moon + weekday - 7 * ((year % 19 + 11 * moon + 22 * weekday) // 451) + 114
    month, day = divmod(adjustment, 31)
    return date(year, month, day + 1)


def _first_weekday(year: int, month: int, weekday: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7)


def _nth_weekday(year: int, month: int, weekday: int, occurrence: int) -> date:
    return _first_weekday(year, month, weekday) + timedelta(days=7 * (occurrence - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    last = date(year, month + 1, 1) - timedelta(days=1) if month < 12 else date(year, 12, 31)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _xnys_holidays(year: int) -> set[date]:
    """Major XNYS full-day closures for a deterministic local daily calendar."""
    return set(_xnys_holidays_frozen(year))


@lru_cache(maxsize=256)
def _xnys_holidays_frozen(year: int) -> frozenset[date]:
    """Memoized per year; the holiday rules are pure functions of the year."""
    holidays = {
        _observed_new_year(year),
        _nth_weekday(year, 1, 0, 3),  # Martin Luther King Jr. Day
        _nth_weekday(year, 2, 0, 3),  # Presidents' Day
        _last_weekday(year, 5, 0),  # Memorial Day
        _observed_fixed_holiday(year, 7, 4),
        _first_weekday(year, 9, 0),  # Labor Day
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving
        _observed_fixed_holiday(year, 12, 25),
        _easter_sunday(year) - timedelta(days=2),  # Good Friday
    }
    if year >= 2022:
        holidays.add(_observed_fixed_holiday(year, 6, 19))  # Juneteenth
    holidays.update(_XNYS_AD_HOC_CLOSURES.get(year, set()))
    return frozenset(holidays)


def _xnys_early_closes(year: int) -> set[date]:
    """Recurring XNYS 13:00 ET regular-session closes."""

    return set(_xnys_early_closes_frozen(year))


@lru_cache(maxsize=256)
def _xnys_early_closes_frozen(year: int) -> frozenset[date]:
    holidays = _xnys_holidays_frozen(year)
    thanksgiving = _nth_weekday(year, 11, 3, 4)
    candidates = {
        thanksgiving + timedelta(days=1),
        date(year, 12, 24),
        date(year, 7, 3),
    }
    return frozenset(
        candidate
        for candidate in candidates
        if candidate.weekday() < 5 and candidate not in holidays
    )


def _xnys_session_close_at(session: date) -> datetime:
    close = time(13) if session in _xnys_early_closes(session.year) else time(16)
    return datetime.combine(session, close, tzinfo=_XNYS_TZ).astimezone(UTC)


@lru_cache(maxsize=256)
def _xnys_weekdays_in_year(year: int) -> frozenset[date]:
    """Every Monday-to-Friday date of one year, memoized."""
    day = date(year, 1, 1)
    weekdays: set[date] = set()
    while day.year == year:
        if day.weekday() < 5:
            weekdays.add(day)
        day += timedelta(days=1)
    return frozenset(weekdays)


def _xnys_session_days(start: date, end: date) -> set[date]:
    # Holidays from every year in range apply, exactly as before; only the
    # per-year weekday and holiday sets are now memoized.
    holidays: set[date] = set()
    for year in range(start.year, end.year + 1):
        holidays.update(_xnys_holidays_frozen(year))
    sessions: set[date] = set()
    for year in range(start.year, end.year + 1):
        for day in _xnys_weekdays_in_year(year):
            if start <= day <= end and day not in holidays:
                sessions.add(day)
    return sessions


@dataclass(frozen=True, slots=True)
class UsEquitySessionWindow:
    trade_date: date
    session_code: SessionCode
    opens_at: datetime  # aware UTC
    closes_at: datetime  # aware UTC


def is_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in _xnys_holidays_frozen(day.year)


def is_early_close(day: date) -> bool:
    return day in _xnys_early_closes_frozen(day.year)


def overnight_participates(mic: str | None) -> bool:
    return (mic or "").upper() in OVERNIGHT_MICS


def extended_hours_participates(mic: str | None) -> bool:
    return (mic or "").upper() in EXTENDED_HOURS_MICS


def overnight_open_date(trade_date: date) -> date:
    """Local calendar date on which the overnight into ``trade_date`` opens.

    Monday's overnight opens Sunday; Tuesday-Friday open the previous evening.
    """
    return trade_date - timedelta(days=1)


def _at(day: date, value: time) -> datetime:
    return datetime.combine(day, value, tzinfo=_XNYS_TZ).astimezone(UTC)


def trade_date_for(ts: datetime) -> date:
    """Trade date of an instant: rolls at 20:00 ET; weekends roll to Monday."""
    value = ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)
    local = value.astimezone(_XNYS_TZ)
    day = local.date()
    if local.time() >= TRADE_DATE_ROLL:
        day += timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def session_windows(
    mic: str | None, trade_date: date, *, include_overnight: bool = True
) -> list[UsEquitySessionWindow]:
    """Ordered session windows of one venue for one trade date (UTC instants)."""
    return session_windows_for_mics([mic] if mic else [], trade_date, include_overnight)


def session_windows_for_mics(
    mics: Iterable[str | None], trade_date: date, include_overnight: bool = True
) -> list[UsEquitySessionWindow]:
    """Union of the windows of several venues (earliest open, latest close)."""
    venues = {(m or "").upper() for m in mics if m}
    if not venues or not is_trading_day(trade_date):
        return []
    early = is_early_close(trade_date)
    windows: dict[SessionCode, tuple[datetime, datetime]] = {}

    def merge(code: SessionCode, opens: datetime, closes: datetime) -> None:
        current = windows.get(code)
        windows[code] = (
            (min(current[0], opens), max(current[1], closes)) if current else (opens, closes)
        )

    regular_close = EARLY_REGULAR_CLOSE if early else REGULAR_CLOSE
    for venue in venues:
        merge("regular", _at(trade_date, REGULAR_OPEN), _at(trade_date, regular_close))
        if venue in EXTENDED_HOURS_MICS:
            merge("pre", _at(trade_date, PRE_OPEN), _at(trade_date, REGULAR_OPEN))
            merge(
                "post",
                _at(trade_date, regular_close),
                _at(trade_date, EARLY_POST_CLOSE if early else POST_CLOSE),
            )
        if (
            include_overnight
            and venue in OVERNIGHT_MICS
            and trade_date >= OVERNIGHT_EFFECTIVE_TRADE_DATE
        ):
            merge(
                "overnight",
                _at(overnight_open_date(trade_date), OVERNIGHT_OPEN),
                _at(trade_date, OVERNIGHT_CLOSE),
            )
    return [
        UsEquitySessionWindow(trade_date, code, *windows[code])
        for code in SESSION_CODES
        if code in windows
    ]


def session_windows_between(
    mics: Iterable[str | None],
    start: datetime,
    end: datetime,
    *,
    include_overnight: bool = True,
) -> list[UsEquitySessionWindow]:
    """Windows overlapping [start, end), ordered by open time."""
    start = start if start.tzinfo is not None else start.replace(tzinfo=UTC)
    end = end if end.tzinfo is not None else end.replace(tzinfo=UTC)
    first = start.astimezone(_XNYS_TZ).date()
    last = end.astimezone(_XNYS_TZ).date() + timedelta(days=1)  # overnight attributed ahead
    mic_list = list(mics)
    found: list[UsEquitySessionWindow] = []
    day = first
    while day <= last:
        for window in session_windows_for_mics(mic_list, day, include_overnight):
            if window.opens_at < end and window.closes_at > start:
                found.append(window)
        day += timedelta(days=1)
    return sorted(found, key=lambda item: (item.opens_at, item.closes_at))


def session_code_for(mic: str | None, ts: datetime) -> SessionCode | None:
    """Session an instant falls in for a venue, or None when the venue is closed."""
    value = ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)
    value = value.astimezone(UTC)
    candidates = {trade_date_for(value), value.astimezone(_XNYS_TZ).date()}
    for day in sorted(candidates):
        for window in session_windows(mic, day):
            if window.opens_at <= value < window.closes_at:
                return window.session_code
    return None


def instrument_uses_trade_date(calendar: str | None) -> bool:
    """Trade-date (20:00 ET roll) bucketing applies to XNYS-calendar equities only."""
    return calendar == "XNYS"
