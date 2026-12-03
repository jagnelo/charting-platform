"""Versioned exchange-session lookup used by refresh/freshness services."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.exchange import Exchange
from app.models.market_data_foundation import (
    CalendarExceptionKind,
    ExchangeCalendarException,
    ExchangeSessionRule,
)
from app.services.us_equity_sessions import EXTENDED_HOURS_MICS

_XNYS_CALENDAR_CASH_EQUITY_MICS = frozenset({"XNYS", "ARCX", "XNAS", "BATS"})
NEXT_BUSINESS_DAY_RULE = "next_business_day"


@dataclass(frozen=True, slots=True)
class SessionWindow:
    exchange_id: int
    session_code: str
    trade_date: date
    opens_at: datetime
    closes_at: datetime
    source: str


def _attributed_trade_date(open_date: date) -> date:
    """Next weekday after the local date an overnight session opens on."""
    day = open_date + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


async def resolve_session_window(
    db: AsyncSession,
    exchange_id: int,
    trade_date: date,
    *,
    session_code: str = "regular",
) -> SessionWindow | None:
    """Resolve one session window from the versioned rules.

    ``trade_date`` is the local calendar date the session OPENS on, which for
    ``regular``/``pre``/``post`` is the trade date. An ``overnight`` rule
    (``trade_date_rule == "next_business_day"``) opens the evening before its
    trade date (Sunday 21:00 ET is Monday's overnight), so the returned
    window's ``trade_date`` is the following business day and the holiday check
    is made against that attributed date.
    """

    exchange = await db.get(Exchange, exchange_id)
    if exchange is None or not exchange.timezone:
        return None
    exception = (
        await db.execute(
            select(ExchangeCalendarException).where(
                ExchangeCalendarException.exchange_id == exchange_id,
                ExchangeCalendarException.session_date == trade_date,
                ExchangeCalendarException.session_code == session_code,
            )
        )
    ).scalar_one_or_none()
    if exception and exception.exception_kind in {
        CalendarExceptionKind.HOLIDAY,
        CalendarExceptionKind.CLOSED,
    }:
        return None
    mic = (exchange.mic or "").upper()
    is_us = (exchange.country_code or "").upper() == "US"
    uses_us_regular_calendar = (
        is_us and mic in _XNYS_CALENDAR_CASH_EQUITY_MICS and session_code == "regular"
    )
    uses_us_extended_calendar = (
        is_us and mic in EXTENDED_HOURS_MICS and session_code in {"pre", "post", "overnight"}
    )
    has_xnys_early_close = False
    if (uses_us_regular_calendar or uses_us_extended_calendar) and exception is None:
        from app.services.ohlcv_coverage import _xnys_early_closes, _xnys_holidays

        attributed = (
            _attributed_trade_date(trade_date) if session_code == "overnight" else trade_date
        )
        if attributed in _xnys_holidays(attributed.year):
            return None
        has_xnys_early_close = attributed in _xnys_early_closes(attributed.year)
    rule = (
        await db.execute(
            select(ExchangeSessionRule)
            .where(
                ExchangeSessionRule.exchange_id == exchange_id,
                ExchangeSessionRule.session_code == session_code,
                ExchangeSessionRule.weekday == trade_date.weekday(),
                ExchangeSessionRule.valid_from <= trade_date,
                (
                    ExchangeSessionRule.valid_to.is_(None)
                    | (ExchangeSessionRule.valid_to >= trade_date)
                ),
            )
            .order_by(ExchangeSessionRule.valid_from.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if rule is None:
        return None
    open_time = exception.opens_at if exception and exception.opens_at else rule.opens_at
    close_time = (
        exception.closes_at
        if exception and exception.closes_at
        else time(13)
        if has_xnys_early_close and session_code == "regular"
        else time(17)
        if has_xnys_early_close and session_code == "post"
        else rule.closes_at
    )
    if has_xnys_early_close and session_code == "post" and not (exception and exception.opens_at):
        open_time = time(13)
    if open_time is None or close_time is None:
        return None
    zone = ZoneInfo(exchange.timezone)
    opens = datetime.combine(trade_date, open_time, tzinfo=zone)
    close_date = trade_date + timedelta(days=1) if rule.crosses_midnight else trade_date
    closes = datetime.combine(close_date, close_time, tzinfo=zone)
    return SessionWindow(
        exchange_id=exchange_id,
        session_code=session_code,
        trade_date=(
            _attributed_trade_date(trade_date)
            if rule.trade_date_rule == NEXT_BUSINESS_DAY_RULE
            else trade_date
        ),
        opens_at=opens.astimezone(UTC),
        closes_at=closes.astimezone(UTC),
        source="calendar_exception" if exception else "session_rule",
    )


def project_to_user_timezone(timestamp: datetime, user_timezone: str) -> datetime:
    """Project an aware UTC timestamp to a validated IANA user timezone."""

    value = timestamp if timestamp.tzinfo is not None else timestamp.replace(tzinfo=UTC)
    return value.astimezone(ZoneInfo(user_timezone))


def is_session_complete(window: SessionWindow, *, now: datetime | None = None) -> bool:
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return current >= window.closes_at
