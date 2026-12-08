"""
Market data service with a provider-agnostic cache boundary.

Synthetic instruments (is_synthetic=True) are routed through the expression
engine rather than fetched from an external provider. Their OHLCV is computed
from constituent bars and written to the standard ohlcv_bar table so the rest
of the system (chart, alert, indicator, screener) reads them transparently.
"""

import asyncio
import hashlib
import logging
from bisect import bisect_left
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, NamedTuple, TypeVar

import numpy as np
from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import NoInspectionAvailable
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.inspection import inspect as sa_inspect
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from app.config import settings
from app.models.data_source import DataSource
from app.models.exchange import Exchange
from app.models.instrument import Instrument
from app.models.listing import InstrumentListing
from app.models.market_data_foundation import AdjustmentBasis, MarketSeries, MarketSeriesDefault
from app.models.ohlcv import TIMEFRAME_SECONDS, OHLCVBar, Timeframe
from app.models.provider_observation import (
    DatasetStatus,
    InstrumentDatasetState,
    InstrumentProfileSnapshot,
    InstrumentSearchSnapshot,
    LatestPriceSnapshot,
    MarketBarObservation,
)
from app.models.provider_runtime import ProviderCapability
from app.providers import (
    ensure_data_source,
    get_provider,
    provider_symbol_for_instrument,
)
from app.providers.alpaca import (
    estimate_latest_ohlcv_request_count,
    estimate_ohlcv_request_count,
)
from app.providers.base import InstrumentProfile
from app.providers.binance import (
    estimate_latest_ohlcv_request_weight,
    estimate_ohlcv_request_weight,
)
from app.providers.crypto_market_data import (
    estimate_bitstamp_latest_ohlcv_request_count,
    estimate_bitstamp_ohlcv_request_count,
    estimate_coinbase_latest_ohlcv_request_count,
    estimate_coinbase_ohlcv_request_count,
    estimate_kraken_latest_ohlcv_request_count,
    estimate_kraken_ohlcv_request_count,
)
from app.providers.errors import (
    ProviderNotConfiguredError,
    ProviderRateLimitError,
    bounded_redact_provider_message,
)
from app.providers.frankfurter import (
    estimate_frankfurter_latest_ohlcv_request_count,
    estimate_frankfurter_ohlcv_request_count,
)
from app.providers.ibkr import (
    estimate_ibkr_current_price_request_count,
    estimate_ibkr_latest_ohlcv_request_count,
    estimate_ibkr_ohlcv_request_count,
)
from app.providers.massive import (
    estimate_latest_ohlcv_request_count as estimate_massive_latest_ohlcv_request_count,
)
from app.providers.massive import (
    estimate_ohlcv_request_count as estimate_massive_ohlcv_request_count,
)
from app.providers.optional_market_data import (
    estimate_fmp_ohlcv_request_count,
    estimate_marketdata_app_latest_ohlcv_credit_count,
    estimate_marketdata_app_ohlcv_credit_count,
    estimate_marketstack_latest_ohlcv_request_count,
    estimate_marketstack_ohlcv_request_count,
    estimate_tiingo_ohlcv_request_count,
    estimate_twelve_data_latest_ohlcv_request_count,
    estimate_twelve_data_ohlcv_request_count,
)
from app.services.distributed_locks import (
    redis_distributed_lock,
    shared_redis_lock_client,
)
from app.services.instrument_mastering import ingest_provider_profile, reconcile_instrument_profile
from app.services.market_series import (
    SeriesScope,
    adjustment_scope_predicate,
    get_or_create_series,
    instrument_has_identity_adjustment,
    label_identity_adjusted,
)
from app.services.negative_memo import shared_memo_known, shared_memo_remember
from app.services.ohlcv_coverage import (
    assess_ohlcv_coverage,
    coverage_calendar_for_instrument,
    coverage_calendar_for_mics,
    missing_range_slices,
    normalize_d1_trade_date_ts,
)
from app.services.provider_observations import (
    store_latest_price_snapshot,
    store_search_snapshot,
)
from app.services.provider_quota_coordinator import (
    ProviderQuotaAdmissionError,
    ProviderQuotaCoordinatorError,
)
from app.services.provider_runtime import (
    ProviderNoDataError,
    ProviderQuotaUnknownError,
    ProviderRequestScopeDeniedError,
    execute_provider_call,
    resolve_provider_chain,
)

logger = logging.getLogger(__name__)
_T = TypeVar("_T")

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_OHLCV_CONFLICT_COLUMNS = [
    "instrument_id",
    "timeframe",
    "ts",
    "is_adjusted",
    "scope_key",
]

# Process-local coalescing for identical interactive refreshes. Durable
# background refresh jobs provide cross-worker coalescing; this map prevents
# concurrent requests handled by one process from independently spending the
# same provider quota before the first transaction commits its bars.
_OHLCV_REFRESH_LOCKS: dict[
    tuple[int, str, datetime, datetime | None, bool, str | None], asyncio.Lock
] = {}
_OHLCV_REFRESH_LOCK_USERS: dict[
    tuple[int, str, datetime, datetime | None, bool, str | None], int
] = {}
_LATEST_PRICE_REFRESH_LOCKS: dict[int, asyncio.Lock] = {}
_LATEST_PRICE_REFRESH_LOCK_USERS: dict[int, int] = {}


def _ohlcv_refresh_lock_key(
    instrument: Instrument,
    timeframe: Timeframe,
    start: datetime,
    end: datetime | None,
    adjusted: bool,
    source_provider: str | None = None,
) -> tuple[int, str, datetime, datetime | None, bool, str | None]:
    return (
        instrument.id,
        timeframe.value,
        _as_utc(start),
        _as_utc(end) if end is not None else None,
        adjusted,
        source_provider.strip().lower() if source_provider else None,
    )


async def _acquire_database_refresh_lock(
    db: AsyncSession,
    lock_key: tuple[int, str, datetime, datetime | None, bool, str | None],
) -> None:
    """Serialize an exact refresh key across PostgreSQL workers/hosts.

    PostgreSQL transaction-scoped advisory locks are deliberately optional:
    SQLite/unit doubles have no equivalent and continue using only the local
    asyncio gate. The lock is held until the refresh transaction commits or
    rolls back, so a waiter can safely re-read the newly persisted coverage.
    """

    bind = getattr(db, "bind", None)
    if bind is None:
        bind = getattr(getattr(db, "sync_session", None), "bind", None)
    if getattr(getattr(bind, "dialect", None), "name", None) != "postgresql":
        return

    digest = hashlib.sha256(repr(lock_key).encode("utf-8")).digest()
    advisory_key = int.from_bytes(digest[:8], byteorder="big", signed=True)
    await db.execute(select(func.pg_advisory_xact_lock(advisory_key)))


def _e2e_fixture_bar_condition():
    """Return the controlled-bar predicate used by seeded visual tests.

    Seeded browser runs must be hermetic: a provider refresh must never mix
    canonical/provider bars into the deterministic e2e_reference dataset.
    Production and ordinary test runs retain the normal provider-neutral read
    path when the flag is disabled.
    """
    return (
        OHLCVBar.data_source_id
        == select(DataSource.id).where(DataSource.name == "e2e_reference").scalar_subquery()
    )


def _default_series_bar_condition(
    instrument_id: int | ColumnElement[int],
    timeframe: Timeframe,
    adjusted: bool,
):
    """Restrict compatibility reads to one selected series.

    New provider writes create an explicit default mapping.  The canonical
    series fallback handles rows created before that mapping existed, while
    the legacy branch keeps old symbol-based rows readable when no series has
    ever been recorded for the scope. ``instrument_id`` may be the outer
    ``OHLCVBar.instrument_id`` expression, which applies this same per-row
    contract to a set-based multi-instrument query without an N+1 lookup.
    """

    adjustment_predicate = adjustment_scope_predicate(adjusted)
    mapping = select(MarketSeriesDefault.market_series_id).where(
        MarketSeriesDefault.instrument_id == instrument_id,
        MarketSeriesDefault.timeframe == timeframe.value,
        MarketSeriesDefault.is_adjusted == adjusted,
    )
    mapped_id = mapping.scalar_subquery()
    mapped_bar = aliased(OHLCVBar)
    mapping_target_has_bars = (
        select(MarketSeriesDefault.id)
        .join(MarketSeries, MarketSeries.id == MarketSeriesDefault.market_series_id)
        .join(mapped_bar, mapped_bar.market_series_id == MarketSeries.id)
        .where(
            MarketSeriesDefault.instrument_id == instrument_id,
            MarketSeriesDefault.timeframe == timeframe.value,
            MarketSeriesDefault.is_adjusted == adjusted,
            MarketSeries.is_active.is_(True),
            mapped_bar.instrument_id == instrument_id,
            mapped_bar.timeframe == timeframe,
            mapped_bar.is_adjusted == adjusted,
            adjustment_predicate,
        )
        .exists()
    )
    canonical = (
        select(MarketSeries.id)
        .where(
            MarketSeries.instrument_id == instrument_id,
            MarketSeries.timeframe == timeframe.value,
            MarketSeries.is_canonical.is_(True),
            MarketSeries.is_active.is_(True),
            adjustment_predicate,
        )
        .order_by(MarketSeries.id)
        .limit(1)
        .correlate(OHLCVBar)
    )
    canonical_id = canonical.scalar_subquery()
    canonical_bar = aliased(OHLCVBar)
    canonical_has_bars = (
        select(canonical_bar.id)
        .where(
            canonical_bar.instrument_id == instrument_id,
            canonical_bar.timeframe == timeframe,
            canonical_bar.is_adjusted == adjusted,
            canonical_bar.market_series_id == canonical_id,
        )
        .exists()
    )
    return or_(
        and_(mapping_target_has_bars, OHLCVBar.market_series_id == mapped_id),
        and_(
            ~mapping_target_has_bars,
            canonical_has_bars,
            OHLCVBar.market_series_id == canonical_id,
        ),
        and_(
            ~mapping_target_has_bars,
            ~canonical_has_bars,
            OHLCVBar.market_series_id.is_(None),
        ),
    )


def _seeded_market_data() -> bool:
    return bool(settings.E2E_SEED_MARKET_DATA)


def _coverage_calendar(instrument: Instrument) -> str | None:
    """Use XNYS only when the instrument has a recognized US equity MIC."""
    return coverage_calendar_for_instrument(instrument)


async def _resolve_coverage_calendar(db: AsyncSession, instrument: Instrument) -> str | None:
    """Coverage calendar without ever lazy-loading ``instrument.listings``.

    Uses the loaded listings when present, otherwise one SELECT of the MICs of
    the instrument's active primary listings (same rule on both paths).
    """

    try:
        state = sa_inspect(instrument)
    except NoInspectionAvailable:
        return _coverage_calendar(instrument)
    if "listings" not in state.unloaded:
        return _coverage_calendar(instrument)
    instrument_id = getattr(instrument, "id", None)
    if instrument_id is None:
        return None
    mics = (
        (
            await db.execute(
                select(Exchange.mic)
                .join(InstrumentListing, InstrumentListing.exchange_id == Exchange.id)
                .where(
                    InstrumentListing.instrument_id == instrument_id,
                    InstrumentListing.is_primary.is_(True),
                    InstrumentListing.is_active.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    return coverage_calendar_for_mics(mics)


def normalize_d1_trade_dates(
    instrument: Instrument,
    bars: list[OHLCVBar],
    *,
    provider_name: str | None = None,
    calendar: str | None = None,
) -> int:
    """Re-label session-start D1 timestamps to the NY-midnight trade date.

    Single ingestion guard for daily bars of XNYS-family instruments: a label at
    or after 20:00 America/New_York (a 23/5 session start such as Sunday 21:00 ET)
    becomes the next calendar date's NY midnight. Labels 00:00-19:59 NY are not
    touched. Logs one warning per batch. Returns the number of re-labelled bars.
    """

    d1_bars = [bar for bar in bars if bar.timeframe == Timeframe.D1]
    calendar = calendar or _coverage_calendar(instrument)
    if not d1_bars or calendar != "XNYS":
        return 0
    changed = 0
    first: tuple[datetime, datetime] | None = None
    for bar in d1_bars:
        normalized = normalize_d1_trade_date_ts(bar.ts)
        if normalized == bar.ts:
            continue
        if first is None:
            first = (bar.ts, normalized)
        bar.ts = normalized
        changed += 1
    if changed:
        logger.warning(
            "Re-labelled %d session-start D1 bar(s) to the trade date for %s via %s "
            "(first %s -> %s)",
            changed,
            instrument.symbol,
            provider_name or "unknown provider",
            first[0].isoformat() if first else None,
            first[1].isoformat() if first else None,
        )
    return changed


async def _get_or_create_datasource(db: AsyncSession) -> DataSource:
    chain = await resolve_provider_chain(db, ProviderCapability.PRICE_HISTORY)
    if chain:
        return chain[0].data_source
    provider_name = settings.PROVIDER_CHAIN_SEEDS.get(
        "price_history", [settings.DEFAULT_MARKET_DATA_PROVIDER]
    )[0]
    return await ensure_data_source(db, provider_name)


async def _latest_window_start(
    db: AsyncSession,
    timeframe: Timeframe,
    limit: int,
) -> datetime:
    chain = await resolve_provider_chain(db, ProviderCapability.PRICE_HISTORY)
    if chain:
        return chain[0].provider.latest_window_start(timeframe, limit)
    return datetime.now(UTC) - timedelta(seconds=TIMEFRAME_SECONDS[timeframe] * limit)


def resolve_provider_symbol_for_instrument(instrument: Instrument) -> str:
    provider_names = settings.PROVIDER_CHAIN_SEEDS.get("price_history") or [
        settings.DEFAULT_MARKET_DATA_PROVIDER
    ]
    return provider_symbol_for_instrument(instrument, provider_names[0])


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _historical_repair_start(
    before: datetime,
    timeframe: Timeframe,
    missing_count: int,
    oldest_cached: datetime | None = None,
) -> datetime:
    """Return a bounded older-tail start instead of requesting the full epoch."""
    anchor = _as_utc(oldest_cached or before)
    overlap_bars = max(1, missing_count) * 2
    return anchor - timedelta(seconds=TIMEFRAME_SECONDS[timeframe] * overlap_bars)


def _is_positive_repair_slice(start: datetime, end: datetime) -> bool:
    """Return whether a repair interval can contain an observable time range.

    The exchange-calendar gap planner intentionally represents a single missing
    session as ``(session, session)``.  That is useful for coverage reporting,
    but it is not a provider request interval: a zero-width request can return
    no rows and incorrectly exhaust the provider chain.  Provider ingestion
    therefore skips these intervals and leaves the calendar gap eligible for a
    later session-specific repair.
    """
    return _as_utc(end) > _as_utc(start)


# One provider request may cover several neighbouring gaps. Thin feeds (the
# free Alpaca IEX feed above all) skip every untraded session of an illiquid
# listing, and asking for each such gap separately cost one rate-limited request
# apiece (one ETF cost 68 requests and three minutes of a worker slot). The span
# stays below the smallest single-request page of any OHLCV adapter, so a gap
# the provider leaves empty inside the span is a real answer, not a truncation.
_REPAIR_GROUP_MAX_BARS = 300


def _repair_request_groups(
    gaps: list[tuple[datetime, datetime, tuple]], timeframe: Timeframe
) -> list[list[tuple[datetime, datetime, tuple]]]:
    """Group ordered repair gaps into provider requests of bounded span."""

    max_span = timedelta(seconds=TIMEFRAME_SECONDS[timeframe] * _REPAIR_GROUP_MAX_BARS)
    groups: list[list[tuple[datetime, datetime, tuple]]] = []
    for gap in sorted(gaps, key=lambda item: _as_utc(item[0])):
        if groups and _as_utc(gap[1]) - _as_utc(groups[-1][0][0]) <= max_span:
            groups[-1].append(gap)
        else:
            groups.append([gap])
    return groups


def _is_recoverable_provider_gap(exc: Exception) -> bool:
    """Identify provider availability failures that may leave cached data usable.

    A provider circuit can open between two repair slices (for example after a
    transient public-endpoint failure).  The runtime historically surfaced
    that state as ``RuntimeError`` rather than ``ProviderNoDataError``.  A
    non-cold range should retain its valid cached bars and continue repairing
    other slices; cold loads still re-raise below.
    """
    return isinstance(exc, ProviderNoDataError) or (
        isinstance(exc, RuntimeError)
        and str(exc).startswith("No enabled providers available for capability")
    )


# A provider's "no usable data" answer for a slice that ended well in the past
# is stable: asking again on every read only burns quota and database work
# (production re-requested the same pre-listing slice every ~12 seconds).
# Remember it per process for a bounded time; recent slices are never memoized
# so fresh bars keep arriving, and a restart costs at most one re-ask.
_NO_DATA_SLICE_TTL = timedelta(hours=12)
_NO_DATA_SLICE_MIN_AGE = timedelta(days=2)
# A slice that ended more than a month ago is a pre-listing or long-dead range
# whose emptiness does not change; every series re-asked it each TTL, a large
# share of Alpaca's daily quota. Keep those answers for a week.
_NO_DATA_SLICE_SETTLED_AGE = timedelta(days=30)
_NO_DATA_SLICE_SETTLED_TTL = timedelta(days=7)
_NO_DATA_SLICE_MAX_ENTRIES = 50_000
_no_data_slices: dict[tuple, datetime] = {}
# The same memo is mirrored best-effort in Redis (same TTL) so a worker restart
# or a second worker does not re-ask the provider; the dict stays the fast path.
_NO_DATA_SLICE_NAMESPACE = "ohlcv-no-data-slice"


def _no_data_slice_key(
    instrument_id: int,
    timeframe: Timeframe,
    adjusted: bool,
    provider_name: str | None,
    start: datetime,
    end: datetime,
) -> tuple:
    return (
        instrument_id,
        timeframe.value,
        bool(adjusted),
        (provider_name or "*").strip().lower(),
        _as_utc(start),
        _as_utc(end),
    )


def _is_definitive_no_data(exc: Exception) -> bool:
    return type(exc) is ProviderNoDataError and "returned no usable data" in str(exc)


def _no_data_slice_is_known(key: tuple, *, now: datetime) -> bool:
    expires = _no_data_slices.get(key)
    if expires is None:
        return False
    if expires <= now:
        _no_data_slices.pop(key, None)
        return False
    return True


def _remember_no_data_slice(key: tuple, *, end: datetime, now: datetime) -> None:
    if _as_utc(end) > now - _NO_DATA_SLICE_MIN_AGE:
        return
    if len(_no_data_slices) >= _NO_DATA_SLICE_MAX_ENTRIES:
        for stale in [k for k, expires in _no_data_slices.items() if expires <= now]:
            del _no_data_slices[stale]
        if len(_no_data_slices) >= _NO_DATA_SLICE_MAX_ENTRIES:
            _no_data_slices.clear()
    settled = _as_utc(end) <= now - _NO_DATA_SLICE_SETTLED_AGE
    _no_data_slices[key] = now + (_NO_DATA_SLICE_SETTLED_TTL if settled else _NO_DATA_SLICE_TTL)


async def _no_data_slices_known_shared(keys: list[tuple], *, now: datetime) -> set[tuple]:
    """Return the keys the shared (Redis) memo knows, warming the local layer."""

    known = await shared_memo_known(_NO_DATA_SLICE_NAMESPACE, keys)
    for key in known:
        # Remaining Redis TTL is unknown cheaply; cap the local copy at the
        # full TTL, which can only lag Redis expiry by the in-process fast path.
        if len(_no_data_slices) < _NO_DATA_SLICE_MAX_ENTRIES:
            _no_data_slices[key] = now + _NO_DATA_SLICE_TTL
    return known


async def _persist_no_data_slices(keys: list[tuple]) -> None:
    """Mirror freshly remembered slices into Redis (only those still held locally)."""

    # Each key keeps the TTL _remember_no_data_slice chose for it (settled,
    # long-past slices are held for a week), so group by remaining lifetime.
    now = datetime.now(UTC)
    by_ttl: dict[int, list[tuple]] = {}
    for key in keys:
        expires = _no_data_slices.get(key)
        if expires is None:
            continue
        # Whole minutes keep one Redis round trip per TTL class.
        ttl_seconds = int((expires - now).total_seconds()) // 60 * 60
        if ttl_seconds > 0:
            by_ttl.setdefault(ttl_seconds, []).append(key)
    for ttl_seconds, held in by_ttl.items():
        await shared_memo_remember(_NO_DATA_SLICE_NAMESPACE, held, ttl_seconds=ttl_seconds)


async def _fresh_latest_price_from_cache(
    db: AsyncSession,
    instrument: Instrument,
) -> float | None:
    now = datetime.now(UTC)
    for resolved in await resolve_provider_chain(db, ProviderCapability.LATEST_PRICE):
        snapshot = (
            await db.execute(
                select(LatestPriceSnapshot)
                .where(
                    LatestPriceSnapshot.instrument_id == instrument.id,
                    LatestPriceSnapshot.data_source_id == resolved.data_source.id,
                    LatestPriceSnapshot.observed_at
                    >= now - timedelta(seconds=resolved.policy.freshness_seconds),
                )
                .order_by(LatestPriceSnapshot.observed_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if snapshot is not None:
            return float(snapshot.price)
    return None


def _search_results_from_payload(payload: dict, *, provider_name: str | None = None) -> list[dict]:
    return [
        {
            "symbol": result.get("symbol", ""),
            "name": result.get("name", ""),
            "exchange": result.get("exchange", ""),
            "type": result.get("instrument_type", ""),
            **({"provider": provider_name} if provider_name else {}),
        }
        for result in payload.get("results", [])
    ]


async def _fresh_search_from_cache(
    db: AsyncSession,
    query: str,
    *,
    source_outcomes: list[dict[str, Any]] | None = None,
) -> list[dict] | None:
    now = datetime.now(UTC)
    merged: list[dict] = []
    seen: set[tuple[str, ...]] = set()
    for resolved in await resolve_provider_chain(
        db,
        ProviderCapability.INSTRUMENT_SEARCH,
        operation="search_instruments",
        provider_symbol=query,
    ):
        snapshot = (
            await db.execute(
                select(InstrumentSearchSnapshot)
                .where(
                    InstrumentSearchSnapshot.data_source_id == resolved.data_source.id,
                    InstrumentSearchSnapshot.query == query,
                    InstrumentSearchSnapshot.observed_at
                    >= now - timedelta(seconds=resolved.policy.freshness_seconds),
                )
                .order_by(InstrumentSearchSnapshot.observed_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if snapshot is None:
            return None
        provider_rows = _search_results_from_payload(
            snapshot.payload, provider_name=resolved.provider_name
        )
        if source_outcomes is not None:
            source_outcomes.append(
                {
                    "provider": resolved.provider_name,
                    "capability": ProviderCapability.INSTRUMENT_SEARCH.value,
                    "operation": "search_instruments",
                    "status": "cache_hit",
                    "reason_code": "fresh_search_snapshot",
                    "result_count": len(provider_rows),
                }
            )
        for item in provider_rows:
            symbol = item.get("symbol", "")
            if not symbol:
                continue
            # Keep exact ticker hits provider-qualified. Acquisition needs to
            # compare each admitted source's own listing/profile authority;
            # collapsing them by symbol makes whichever cache is visited
            # first the only candidate. Fuzzy rows remain merged by symbol so
            # the bounded result page does not fill with duplicate guesses.
            dedupe_key = (
                (
                    "exact",
                    str(item.get("provider") or "").strip().lower(),
                    symbol,
                    str(item.get("exchange") or "").strip().upper(),
                )
                if symbol.strip().upper() == query.strip().upper()
                else ("symbol", symbol)
            )
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            merged.append(item)
    return merged


def _search_priority(query: str, item: dict) -> tuple[int, int, int, int, str]:
    normalized = query.strip().upper()
    symbol = str(item.get("symbol") or "").strip().upper()
    asset_type = str(item.get("type") or "").strip().upper()
    exact = 0 if symbol == normalized else 1
    prefix = 0 if symbol.startswith(normalized) else 1
    contains = 0 if normalized and normalized in symbol else 1
    crypto_penalty = 1 if "CRYPTO" in asset_type and not normalized.endswith("-USD") else 0
    return (exact, prefix, contains, crypto_penalty, symbol)


async def _fresh_profile_from_cache(
    db: AsyncSession,
    *,
    instrument_id: int | None = None,
    provider_symbol: str | None = None,
    provider_name: str | None = None,
) -> InstrumentProfile | None:
    instrument = None
    if instrument_id is not None:
        instrument = await db.get(Instrument, instrument_id)
    elif provider_symbol:
        instrument = (
            await db.execute(
                select(Instrument).where(
                    Instrument.symbol == provider_symbol,
                    Instrument.is_synthetic.is_(False),
                )
            )
        ).scalar_one_or_none()
    if instrument is None:
        return None

    now = datetime.now(UTC)
    provider_ids = {
        resolved.data_source.id: resolved.policy.freshness_seconds
        for resolved in await resolve_provider_chain(
            db,
            ProviderCapability.INSTRUMENT_METADATA,
            operation="get_instrument_profile",
            instrument_id=instrument_id,
            provider_symbol=provider_symbol,
        )
        if provider_name is None or resolved.provider_name == provider_name
    }
    snapshots = (
        (
            await db.execute(
                select(InstrumentProfileSnapshot)
                .where(InstrumentProfileSnapshot.instrument_id == instrument.id)
                .order_by(InstrumentProfileSnapshot.observed_at.desc())
            )
        )
        .scalars()
        .all()
    )
    for snapshot in snapshots:
        freshness = provider_ids.get(snapshot.data_source_id)
        if freshness is None:
            continue
        if _as_utc(snapshot.observed_at) >= now - timedelta(seconds=freshness):
            return await reconcile_instrument_profile(db, instrument)
    return None


_OBSERVATION_VALUE_QUANTUM = {
    "open": Decimal("0.00000001"),
    "high": Decimal("0.00000001"),
    "low": Decimal("0.00000001"),
    "close": Decimal("0.00000001"),
    "vwap": Decimal("0.00000001"),
    "volume": Decimal("0.0001"),
}


def _observation_value_signature(row: Any) -> tuple:
    """Comparable (storage-precision) values that define an observation revision.

    ``row`` is either a persisted observation or an insert mapping; numbers are
    rounded to the column scale so a float/Decimal from the provider compares
    equal to what PostgreSQL stored.
    """

    get = row.get if isinstance(row, dict) else lambda name: getattr(row, name)
    values: list[Any] = []
    for name, quantum in _OBSERVATION_VALUE_QUANTUM.items():
        value = get(name)
        values.append(None if value is None else Decimal(str(value)).quantize(quantum))
    values.append(get("adjustment_basis"))
    values.append(get("adjustment_version"))
    return tuple(values)


async def _latest_observation_signatures(
    db: AsyncSession, *, data_source_id: int, rows: list[dict]
) -> dict[tuple, tuple]:
    """Latest stored value signature per bar key, for the keys in ``rows``."""

    groups: dict[tuple, list[datetime]] = {}
    for row in rows:
        groups.setdefault((row["instrument_id"], row["timeframe"], row["is_adjusted"]), []).append(
            row["ts"]
        )
    latest: dict[tuple, tuple] = {}
    for (instrument_id, timeframe, is_adjusted), stamps in groups.items():
        ranked = (
            select(
                MarketBarObservation.ts,
                MarketBarObservation.scope_key,
                MarketBarObservation.open,
                MarketBarObservation.high,
                MarketBarObservation.low,
                MarketBarObservation.close,
                MarketBarObservation.volume,
                MarketBarObservation.vwap,
                MarketBarObservation.adjustment_basis,
                MarketBarObservation.adjustment_version,
                func.row_number()
                .over(
                    partition_by=(MarketBarObservation.ts, MarketBarObservation.scope_key),
                    order_by=(
                        MarketBarObservation.observed_at.desc(),
                        MarketBarObservation.id.desc(),
                    ),
                )
                .label("rn"),
            )
            .where(
                MarketBarObservation.instrument_id == instrument_id,
                MarketBarObservation.data_source_id == data_source_id,
                MarketBarObservation.timeframe == timeframe,
                MarketBarObservation.is_adjusted.is_(bool(is_adjusted)),
                MarketBarObservation.ts >= min(stamps),
                MarketBarObservation.ts <= max(stamps),
            )
            .subquery()
        )
        result = await db.execute(select(ranked).where(ranked.c.rn == 1))
        for stored in result.all():
            latest[
                (instrument_id, timeframe, bool(is_adjusted), _as_utc(stored.ts), stored.scope_key)
            ] = _observation_value_signature(stored._mapping)
    return latest


async def _record_bar_observations(
    db: AsyncSession,
    bars: list[OHLCVBar],
    *,
    data_source_id: int,
    provider_symbol: str | None,
    observed_at: datetime | None = None,
) -> None:
    """Append provider bar observations, skipping unchanged re-observations.

    ``observed_at`` is part of the unique key, so without a value comparison
    every refresh re-inserted identical OHLCV. A bar is only recorded when no
    observation exists yet for its key or when its values differ from the most
    recent stored observation (a provider revision). Refresh freshness is
    tracked separately (``InstrumentDatasetState`` / ``ohlcv_bar``), not by
    observation rows.
    """

    if not bars:
        return
    observed_at = observed_at or datetime.now(UTC)
    rows = [
        {
            "instrument_id": bar.instrument_id,
            "data_source_id": data_source_id,
            "market_series_id": bar.market_series_id,
            "provider_symbol": provider_symbol,
            "timeframe": bar.timeframe,
            "session": bar.session,
            "scope_key": _bar_scope_key(bar),
            "ts": bar.ts,
            "observed_at": observed_at,
            "open": bar.open,
            "high": bar.high,
            "low": bar.low,
            "close": bar.close,
            "volume": bar.volume,
            "vwap": bar.vwap,
            "is_adjusted": bar.is_adjusted,
            "adjustment_basis": bar.adjustment_basis,
            "adjustment_version": bar.adjustment_version,
            "source_payload": bar.provenance,
        }
        for bar in bars
    ]
    latest = await _latest_observation_signatures(db, data_source_id=data_source_id, rows=rows)
    if latest:
        rows = [
            row
            for row in rows
            if latest.get(
                (
                    row["instrument_id"],
                    row["timeframe"],
                    bool(row["is_adjusted"]),
                    _as_utc(row["ts"]),
                    row["scope_key"],
                )
            )
            != _observation_value_signature(row)
        ]
    if not rows:
        return
    await db.execute(
        # Use the column conflict target instead of the constraint name so the
        # persistence boundary remains executable on both PostgreSQL and the
        # SQLite-backed unit/integration fixtures.  Raw observations are
        # immutable evidence: a retry with the same observation timestamp must
        # never overwrite the provider payload already retained.
        pg_insert(MarketBarObservation).on_conflict_do_nothing(
            index_elements=[
                "instrument_id",
                "data_source_id",
                "timeframe",
                "ts",
                "is_adjusted",
                "scope_key",
                "observed_at",
            ]
        ),
        rows,
    )


async def _touch_ohlcv_dataset_state(
    db: AsyncSession,
    instrument: Instrument,
    *,
    data_source_id: int,
    timeframe: Timeframe,
    adjusted: bool,
    bars: list[OHLCVBar],
    fetched_at: datetime | None = None,
) -> None:
    fetched_at = fetched_at or datetime.now(UTC)
    dataset_key = f"{timeframe.value}:{'adj' if adjusted else 'raw'}"
    state = (
        await db.execute(
            select(InstrumentDatasetState).where(
                InstrumentDatasetState.instrument_id == instrument.id,
                InstrumentDatasetState.data_source_id == data_source_id,
                InstrumentDatasetState.dataset_type == "ohlcv",
                InstrumentDatasetState.dataset_key == dataset_key,
            )
        )
    ).scalar_one_or_none()
    if state is None:
        state = InstrumentDatasetState(
            instrument_id=instrument.id,
            data_source_id=data_source_id,
            dataset_type="ohlcv",
            dataset_key=dataset_key,
        )
        db.add(state)
    state.status = DatasetStatus.FRESH if bars else DatasetStatus.PENDING
    state.observed_at = fetched_at
    state.fetched_at = fetched_at
    state.stale_after = fetched_at + _TF_STALENESS.get(timeframe, timedelta(minutes=20))
    if bars:
        state.coverage_start = min(bar.ts for bar in bars)
        state.coverage_end = max(bar.ts for bar in bars)
        state.extra_data = {"bar_count": len(bars), "adjusted": adjusted}


async def persist_price_history_bars(
    db: AsyncSession,
    instrument: Instrument,
    *,
    data_source_id: int,
    provider_symbol: str | None,
    timeframe: Timeframe,
    adjusted: bool,
    bars: list[OHLCVBar],
    observed_at: datetime | None = None,
    use_upsert: bool = True,
) -> None:
    if not bars:
        return
    if any(bar.timeframe == Timeframe.D1 for bar in bars):
        normalize_d1_trade_dates(
            instrument,
            bars,
            provider_name=provider_symbol,
            calendar=await _resolve_coverage_calendar(db, instrument),
        )
    await _record_bar_observations(
        db,
        bars,
        data_source_id=data_source_id,
        provider_symbol=provider_symbol,
        observed_at=observed_at,
    )
    insert_stmt = pg_insert(OHLCVBar)
    if use_upsert:
        insert_stmt = insert_stmt.on_conflict_do_update(
            index_elements=_OHLCV_CONFLICT_COLUMNS,
            set_={
                "open": insert_stmt.excluded.open,
                "high": insert_stmt.excluded.high,
                "low": insert_stmt.excluded.low,
                "close": insert_stmt.excluded.close,
                "volume": insert_stmt.excluded.volume,
                "vwap": insert_stmt.excluded.vwap,
                "data_source_id": insert_stmt.excluded.data_source_id,
                "market_series_id": insert_stmt.excluded.market_series_id,
                "session": insert_stmt.excluded.session,
                "scope_key": insert_stmt.excluded.scope_key,
                "adjustment_basis": insert_stmt.excluded.adjustment_basis,
                "adjustment_version": insert_stmt.excluded.adjustment_version,
                "provenance": insert_stmt.excluded.provenance,
            },
        )
    else:
        insert_stmt = insert_stmt.on_conflict_do_nothing(index_elements=_OHLCV_CONFLICT_COLUMNS)
    await db.execute(insert_stmt, [_bar_as_dict(bar) for bar in bars])
    await _touch_ohlcv_dataset_state(
        db,
        instrument,
        data_source_id=data_source_id,
        timeframe=timeframe,
        adjusted=adjusted,
        bars=bars,
        fetched_at=observed_at,
    )


async def recompute_synthetic_ohlcv(
    db: AsyncSession,
    instrument: Instrument,
    timeframe: Timeframe,
) -> list[OHLCVBar]:
    """
    Recompute and persist the full OHLCV cache for a synthetic instrument by
    fetching all constituent bars, aligning them to common timestamps, evaluating
    the expression, and upserting the results into ohlcv_bar.

    Called after any constituent's OHLCV is updated.
    """
    from app.models.synthetic_constituent import SyntheticConstituent
    from app.services.expression_engine import compute_synthetic_ohlcv

    if not instrument.is_synthetic or not instrument.expression:
        return []

    datasource = await _get_or_create_datasource(db)

    # Load constituent rows
    constituents_result = await db.execute(
        select(SyntheticConstituent).where(
            SyntheticConstituent.synthetic_instrument_id == instrument.id
        )
    )
    constituents = list(constituents_result.scalars().all())
    if not constituents:
        return []

    # Fetch each constituent's bars for the timeframe, falling back to the configured
    # market-data provider if the DB is cold.
    constituent_bars: dict[str, list[OHLCVBar]] = {}
    datasource = await _get_or_create_datasource(db)
    for c in constituents:
        stmt = (
            select(OHLCVBar)
            .where(
                OHLCVBar.instrument_id == c.constituent_instrument_id,
                OHLCVBar.timeframe == timeframe,
                OHLCVBar.is_adjusted.is_(True),
                _default_series_bar_condition(c.constituent_instrument_id, timeframe, True),
            )
            .order_by(OHLCVBar.ts)
        )
        bars = list((await db.execute(stmt)).scalars().all())
        if not bars:
            # DB is cold for this constituent — bootstrap from the default provider.
            const_instr = await db.get(Instrument, c.constituent_instrument_id)
            if const_instr is not None:
                await db.refresh(const_instr, ["listings"])
                new_bars = await _fetch_provider_latest(db, const_instr, timeframe, 500, True)
                if new_bars:
                    try:
                        await db.execute(
                            pg_insert(OHLCVBar).on_conflict_do_nothing(
                                index_elements=_OHLCV_CONFLICT_COLUMNS
                            ),
                            [_bar_as_dict(b) for b in new_bars],
                        )
                        await db.commit()
                        bars = list((await db.execute(stmt)).scalars().all())
                    except Exception as e:
                        await db.rollback()
                        logger.error(
                            f"Failed to bootstrap bars for constituent {const_instr.symbol}: {e}"
                        )
        constituent_bars[c.ticker_alias.upper()] = bars

    if not constituent_bars:
        return []

    # Build timestamp intersection across all constituents
    ts_sets = [
        {b.ts.replace(tzinfo=UTC) if b.ts.tzinfo is None else b.ts for b in bars}
        for bars in constituent_bars.values()
    ]
    common_ts = sorted(ts_sets[0].intersection(*ts_sets[1:]))
    if not common_ts:
        return []

    ts_index = {ts: i for i, ts in enumerate(common_ts)}

    def align(bars: list[OHLCVBar]) -> dict[str, np.ndarray]:
        n = len(common_ts)
        opens = np.full(n, np.nan)
        highs = np.full(n, np.nan)
        lows = np.full(n, np.nan)
        closes = np.full(n, np.nan)
        for b in bars:
            ts = b.ts.replace(tzinfo=UTC) if b.ts.tzinfo is None else b.ts
            idx = ts_index.get(ts)
            if idx is not None:
                opens[idx] = float(b.open)
                highs[idx] = float(b.high)
                lows[idx] = float(b.low)
                closes[idx] = float(b.close)
        return {"open": opens, "high": highs, "low": lows, "close": closes}

    constituent_ohlcv = {ticker: align(bars) for ticker, bars in constituent_bars.items()}

    synthetic = compute_synthetic_ohlcv(instrument.expression, constituent_ohlcv)

    # Build OHLCVBar objects
    new_bars = []
    for i, ts in enumerate(common_ts):
        o = synthetic["open"][i]
        h = synthetic["high"][i]
        lv = synthetic["low"][i]
        c = synthetic["close"][i]
        if any(np.isnan(v) for v in [o, h, lv, c]):
            continue
        new_bars.append(
            {
                "instrument_id": instrument.id,
                "data_source_id": datasource.id,
                "timeframe": timeframe,
                "ts": ts,
                "open": Decimal(str(round(o, 8))),
                "high": Decimal(str(round(h, 8))),
                "low": Decimal(str(round(lv, 8))),
                "close": Decimal(str(round(c, 8))),
                "volume": None,
                "vwap": None,
                "is_adjusted": True,
                "session": "regular",
                "scope_key": "legacy:regular",
                "adjustment_basis": "derived",
                "adjustment_version": "expression-engine",
                "provenance": {
                    "provider": "synthetic_expression",
                    "expression": instrument.expression,
                    "constituent_instrument_ids": [
                        c.constituent_instrument_id for c in constituents
                    ],
                },
            }
        )

    if new_bars:
        try:
            await db.execute(
                pg_insert(OHLCVBar).on_conflict_do_update(
                    index_elements=_OHLCV_CONFLICT_COLUMNS,
                    set_={
                        "open": pg_insert(OHLCVBar).excluded.open,
                        "high": pg_insert(OHLCVBar).excluded.high,
                        "low": pg_insert(OHLCVBar).excluded.low,
                        "close": pg_insert(OHLCVBar).excluded.close,
                        "data_source_id": pg_insert(OHLCVBar).excluded.data_source_id,
                        "session": pg_insert(OHLCVBar).excluded.session,
                        "adjustment_basis": pg_insert(OHLCVBar).excluded.adjustment_basis,
                        "adjustment_version": pg_insert(OHLCVBar).excluded.adjustment_version,
                        "provenance": pg_insert(OHLCVBar).excluded.provenance,
                    },
                ),
                new_bars,
            )
            await db.commit()
        except Exception as e:
            await db.rollback()
            logger.error(f"Failed to upsert synthetic bars for {instrument.symbol}: {e}")

    # Return ORM objects
    stmt = (
        select(OHLCVBar)
        .where(
            OHLCVBar.instrument_id == instrument.id,
            OHLCVBar.timeframe == timeframe,
            OHLCVBar.is_adjusted.is_(True),
            _default_series_bar_condition(instrument.id, timeframe, True),
        )
        .order_by(OHLCVBar.ts)
    )
    return list((await db.execute(stmt)).scalars().all())


async def fetch_ohlcv(
    db: AsyncSession,
    instrument: Instrument,
    timeframe: Timeframe,
    start: datetime,
    end: datetime | None = None,
    adjusted: bool = True,
    *,
    allow_provider_fetch: bool = True,
    redis: Any = None,
    source_provider: str | None = None,
) -> list[OHLCVBar]:
    """Read/refresh OHLCV with identical in-process requests coalesced.

    The lock covers the complete cache-read, provider-refresh, and persistence
    transaction. A waiter therefore re-enters the implementation only after
    the first caller has committed, allowing the normal coverage check to
    return the newly persisted bars without another provider request. Local
    only and synthetic reads remain lock-free. When explicitly enabled, the
    same key is also held in Redis so deployments that do not share one
    PostgreSQL transaction boundary still coalesce refreshes safely.
    """

    return await _with_ohlcv_refresh_gate(
        instrument,
        timeframe,
        start,
        end,
        adjusted,
        allow_provider_fetch=allow_provider_fetch,
        redis=redis,
        source_provider=source_provider,
        operation=lambda: _fetch_ohlcv_impl(
            db,
            instrument,
            timeframe,
            start,
            end,
            adjusted,
            allow_provider_fetch=allow_provider_fetch,
            source_provider=source_provider,
        ),
    )


async def _with_ohlcv_refresh_gate(
    instrument: Instrument,
    timeframe: Timeframe,
    start: datetime,
    end: datetime | None,
    adjusted: bool,
    *,
    allow_provider_fetch: bool,
    redis: Any = None,
    source_provider: str | None = None,
    operation: Callable[[], Awaitable[_T]],
) -> _T:
    """Coalesce one provider-capable OHLCV operation in this process.

    The operation is supplied as a coroutine factory so cache-only and
    synthetic reads avoid creating or retaining an unnecessary lock. Callers
    use stable sentinels for implicit latest/page ranges, keeping those paths
    coordinated without pretending that their provider request shape is the
    same as an explicit historical range.
    """

    if not allow_provider_fetch or instrument.is_synthetic:
        return await operation()

    lock_key = _ohlcv_refresh_lock_key(
        instrument, timeframe, start, end, adjusted, source_provider=source_provider
    )
    lock = _OHLCV_REFRESH_LOCKS.setdefault(lock_key, asyncio.Lock())
    _OHLCV_REFRESH_LOCK_USERS[lock_key] = _OHLCV_REFRESH_LOCK_USERS.get(lock_key, 0) + 1
    try:
        async with lock:
            distributed_redis = None
            if settings.OHLCV_DISTRIBUTED_LOCK_ENABLED:
                distributed_redis = redis or shared_redis_lock_client()
            if distributed_redis is None:
                return await operation()
            async with redis_distributed_lock(
                distributed_redis,
                namespace="ohlcv-refresh",
                identity=repr(lock_key),
                ttl_seconds=settings.OHLCV_DISTRIBUTED_LOCK_TTL_SECONDS,
                blocking_timeout_seconds=settings.OHLCV_DISTRIBUTED_LOCK_WAIT_SECONDS,
                retry_interval_seconds=settings.OHLCV_DISTRIBUTED_LOCK_RETRY_SECONDS,
            ):
                return await operation()
    finally:
        remaining = _OHLCV_REFRESH_LOCK_USERS[lock_key] - 1
        if remaining:
            _OHLCV_REFRESH_LOCK_USERS[lock_key] = remaining
        else:
            _OHLCV_REFRESH_LOCK_USERS.pop(lock_key, None)
            _OHLCV_REFRESH_LOCKS.pop(lock_key, None)


async def _with_latest_price_refresh_gate(
    instrument: Instrument,
    *,
    redis: Any = None,
    operation: Callable[[], Awaitable[_T]],
) -> _T:
    """Coalesce latest-price refreshes across local workers and opt-in Redis.

    The latest-price cache is checked again inside the gate by the operation
    factory. This ensures a waiter returns the first worker's persisted
    observation instead of issuing a second provider request. The Redis leg
    is opt-in and fail-closed under the same bounded deployment settings as
    canonical OHLCV refresh coordination.
    """

    lock_key = int(instrument.id)
    lock = _LATEST_PRICE_REFRESH_LOCKS.setdefault(lock_key, asyncio.Lock())
    _LATEST_PRICE_REFRESH_LOCK_USERS[lock_key] = (
        _LATEST_PRICE_REFRESH_LOCK_USERS.get(lock_key, 0) + 1
    )
    try:
        async with lock:
            distributed_redis = None
            if settings.OHLCV_DISTRIBUTED_LOCK_ENABLED:
                distributed_redis = redis or shared_redis_lock_client()
            if distributed_redis is None:
                return await operation()
            async with redis_distributed_lock(
                distributed_redis,
                namespace="latest-price-refresh",
                identity=repr(lock_key),
                ttl_seconds=settings.OHLCV_DISTRIBUTED_LOCK_TTL_SECONDS,
                blocking_timeout_seconds=settings.OHLCV_DISTRIBUTED_LOCK_WAIT_SECONDS,
                retry_interval_seconds=settings.OHLCV_DISTRIBUTED_LOCK_RETRY_SECONDS,
            ):
                return await operation()
    finally:
        remaining = _LATEST_PRICE_REFRESH_LOCK_USERS[lock_key] - 1
        if remaining:
            _LATEST_PRICE_REFRESH_LOCK_USERS[lock_key] = remaining
        else:
            _LATEST_PRICE_REFRESH_LOCK_USERS.pop(lock_key, None)
            _LATEST_PRICE_REFRESH_LOCKS.pop(lock_key, None)


@dataclass(frozen=True)
class _CachedBarScope:
    predicates: list
    base_predicates: list
    source_predicates: list
    selected_series_id: int | None


class CachedBarKey(NamedTuple):
    """The two bar fields coverage and series selection read, without the row."""

    ts: datetime
    market_series_id: int | None


async def _cached_bar_scope(
    db: AsyncSession,
    instrument: Instrument,
    timeframe: Timeframe,
    start: datetime,
    end: datetime,
    adjusted: bool,
    *,
    source_provider: str | None,
) -> _CachedBarScope:
    """Build the stored-bar predicates ``fetch_ohlcv`` reads its cache with."""

    predicates = [
        OHLCVBar.instrument_id == instrument.id,
        OHLCVBar.timeframe == timeframe,
        OHLCVBar.ts >= start,
        OHLCVBar.ts <= end,
        OHLCVBar.is_adjusted == adjusted,
    ]
    base_predicates = list(predicates)
    source_id = None
    selected_series_id = None
    source_predicates = []
    if source_provider:
        source_id = (
            await db.execute(
                select(DataSource.id).where(
                    func.lower(DataSource.name) == source_provider.strip().lower()
                )
            )
        ).scalar_one_or_none()
        if source_id is None:
            raise ProviderNoDataError("selected history provider is not registered")
        selected_series_id = (
            await db.execute(
                select(MarketSeries.id)
                .where(
                    MarketSeries.data_source_id == source_id,
                    MarketSeries.instrument_id == instrument.id,
                    MarketSeries.timeframe == timeframe.value,
                    MarketSeries.is_active.is_(True),
                    MarketSeries.is_canonical.is_(True),
                    adjustment_scope_predicate(adjusted),
                )
                .order_by(MarketSeries.created_at.desc(), MarketSeries.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        source_predicates = [
            OHLCVBar.data_source_id == source_id,
            OHLCVBar.market_series_id == MarketSeries.id,
            OHLCVBar.is_derived.is_(False),
        ]
        if selected_series_id is None:
            # The fetch path will create this provider's first scoped series;
            # on the next read it becomes the exact cache identity.
            selected_series_predicate = MarketSeries.id.is_(None)
        else:
            selected_series_predicate = MarketSeries.id == selected_series_id
        predicates.extend(
            [
                *source_predicates,
                selected_series_predicate,
            ]
        )
    else:
        predicates.append(_default_series_bar_condition(instrument.id, timeframe, adjusted))
    if _seeded_market_data():
        predicates.append(_e2e_fixture_bar_condition())
    return _CachedBarScope(
        predicates=predicates,
        base_predicates=base_predicates,
        source_predicates=source_predicates,
        selected_series_id=selected_series_id,
    )


async def load_cached_bar_keys(
    db: AsyncSession,
    instrument: Instrument,
    timeframe: Timeframe,
    start: datetime,
    end: datetime | None = None,
    adjusted: bool = True,
    *,
    source_provider: str | None = None,
) -> list[CachedBarKey]:
    """Return ``(ts, market_series_id)`` for the bars a local-only
    ``fetch_ohlcv`` would return, without materializing ORM rows.

    A deep intraday range holds tens of thousands of bars; as full rows one
    such read costs hundreds of MB of worker memory, while coverage checks and
    default-series selection need only these two columns.
    """

    if instrument.is_synthetic:
        bars = await fetch_ohlcv(
            db, instrument, timeframe, start, end, adjusted, allow_provider_fetch=False
        )
        return [CachedBarKey(bar.ts, bar.market_series_id) for bar in bars]
    await _acquire_database_refresh_lock(
        db,
        _ohlcv_refresh_lock_key(
            instrument, timeframe, start, end, adjusted, source_provider=source_provider
        ),
    )
    if end is None:
        end = datetime.now(UTC)
    scope = await _cached_bar_scope(
        db, instrument, timeframe, start, end, adjusted, source_provider=source_provider
    )
    stmt = (
        select(OHLCVBar.ts, OHLCVBar.market_series_id)
        .where(and_(*scope.predicates))
        .order_by(OHLCVBar.ts)
    )
    return [
        CachedBarKey(ts if ts.tzinfo else ts.replace(tzinfo=UTC), series_id)
        for ts, series_id in (await db.execute(stmt)).all()
    ]


async def _fetch_ohlcv_impl(
    db: AsyncSession,
    instrument: Instrument,
    timeframe: Timeframe,
    start: datetime,
    end: datetime | None = None,
    adjusted: bool = True,
    *,
    allow_provider_fetch: bool = True,
    source_provider: str | None = None,
) -> list[OHLCVBar]:
    # Synthetic instruments use computed OHLCV, not an external provider.
    if instrument.is_synthetic:
        bars = await recompute_synthetic_ohlcv(db, instrument, timeframe)
        if end is None:
            end = datetime.now(UTC)
        return [b for b in bars if b.ts >= start and b.ts <= end]

    await _acquire_database_refresh_lock(
        db,
        _ohlcv_refresh_lock_key(
            instrument, timeframe, start, end, adjusted, source_provider=source_provider
        ),
    )

    if end is None:
        end = datetime.now(UTC)

    scope = await _cached_bar_scope(
        db, instrument, timeframe, start, end, adjusted, source_provider=source_provider
    )
    predicates = scope.predicates
    base_predicates = scope.base_predicates
    source_predicates = scope.source_predicates
    selected_series_id = scope.selected_series_id
    stmt = select(OHLCVBar).where(and_(*predicates)).order_by(OHLCVBar.ts)
    cached = list((await db.execute(stmt)).scalars().all())

    # A seeded visual run is intentionally local-only.  Returning the fixture
    # range here prevents a cold or stale fixture from opening the provider
    # chain and reintroducing nondeterministic bars.
    if _seeded_market_data():
        return cached

    if not allow_provider_fetch:
        cached.sort(key=lambda b: b.ts)
        return cached

    calendar = _coverage_calendar(instrument)
    if _needs_fetch_for_range(cached, timeframe, start, end, calendar=calendar):
        repair_slices = missing_range_slices(cached, timeframe, start, end, calendar=calendar)
        # A current-window request may have no obvious bounded gap while still
        # needing a freshness refresh. In that case retain the existing range
        # fetch semantics; historical/internal gaps use only their slices.
        if not repair_slices:
            repair_slices = [(start, end)]
        new_bars: list[OHLCVBar] = []
        pending: list[tuple[datetime, datetime, tuple]] = []
        for repair_start, repair_end in repair_slices:
            if not _is_positive_repair_slice(repair_start, repair_end):
                continue
            slice_key = _no_data_slice_key(
                instrument.id, timeframe, adjusted, source_provider, repair_start, repair_end
            )
            if cached and _no_data_slice_is_known(slice_key, now=datetime.now(UTC)):
                continue
            pending.append((repair_start, repair_end, slice_key))
        if cached and pending:
            shared_known = await _no_data_slices_known_shared(
                [item[2] for item in pending], now=datetime.now(UTC)
            )
            if shared_known:
                pending = [item for item in pending if item[2] not in shared_known]
        for group in _repair_request_groups(pending, timeframe):
            request_start, request_end = group[0][0], group[-1][1]
            try:
                fetched = await _fetch_provider(
                    db,
                    instrument,
                    timeframe,
                    request_start,
                    request_end,
                    adjusted,
                    provider_name=source_provider,
                )
            except Exception as exc:
                if not _is_recoverable_provider_gap(exc) or not cached:
                    raise
                if _is_definitive_no_data(exc):
                    for _gap_start, gap_end, slice_key in group:
                        _remember_no_data_slice(slice_key, end=gap_end, now=datetime.now(UTC))
                    await _persist_no_data_slices([item[2] for item in group])
                logger.warning(
                    "Skipping unavailable provider repair slice %s %s %s to %s (%d gaps): %s",
                    instrument.symbol,
                    timeframe.value,
                    request_start,
                    request_end,
                    len(group),
                    bounded_redact_provider_message(exc),
                )
                continue
            new_bars.extend(fetched)
            if len(group) > 1:
                remembered_keys: list[tuple] = []
                # The provider answered for the whole span, so a gap it left
                # empty is as definitive as a per-gap no-data answer (thin
                # feeds skip untraded sessions of illiquid listings).
                returned = sorted(_as_utc(bar.ts) for bar in fetched)
                for gap_start, gap_end, slice_key in group:
                    index = bisect_left(returned, _as_utc(gap_start))
                    if index == len(returned) or returned[index] > _as_utc(gap_end):
                        _remember_no_data_slice(slice_key, end=gap_end, now=datetime.now(UTC))
                        remembered_keys.append(slice_key)
                await _persist_no_data_slices(remembered_keys)
        if new_bars:
            try:
                await db.execute(
                    pg_insert(OHLCVBar).on_conflict_do_nothing(
                        index_elements=_OHLCV_CONFLICT_COLUMNS
                    ),
                    [_bar_as_dict(b) for b in new_bars],
                )
                await db.commit()
            except Exception as e:
                await db.rollback()
                logger.error(f"Failed to save bars: {e}")

        # Re-query after insert so cached reflects actual DB state with valid ORM objects.
        # When the request created a provider's first series, the initial cache
        # statement intentionally matched no series. Rebuild that source filter
        # from the series attached to the persisted response instead of reusing
        # the pre-transport ``MarketSeries.id IS NULL`` predicate.
        if source_provider and selected_series_id is None and new_bars:
            created_series_ids = {
                int(bar.market_series_id) for bar in new_bars if bar.market_series_id is not None
            }
            if len(created_series_ids) == 1:
                created_series_id = next(iter(created_series_ids))
                refreshed_stmt = select(OHLCVBar).where(
                    and_(
                        *base_predicates,
                        *source_predicates,
                        MarketSeries.id == created_series_id,
                    )
                )
                if _seeded_market_data():
                    refreshed_stmt = refreshed_stmt.where(_e2e_fixture_bar_condition())
                stmt = refreshed_stmt.order_by(OHLCVBar.ts)
        cached = list((await db.execute(stmt)).scalars().all())

    cached.sort(key=lambda b: b.ts)
    return cached


_TF_STALENESS: dict[Timeframe, timedelta] = {
    Timeframe.M1: timedelta(minutes=1),
    Timeframe.M5: timedelta(minutes=5),
    Timeframe.M15: timedelta(minutes=15),
    Timeframe.M30: timedelta(minutes=30),
    Timeframe.H1: timedelta(hours=1),
    Timeframe.H2: timedelta(hours=2),
    Timeframe.H4: timedelta(hours=4),
    Timeframe.H12: timedelta(hours=12),
    Timeframe.D1: timedelta(days=1),
    Timeframe.W1: timedelta(weeks=1),
    Timeframe.MN: timedelta(days=31),
    Timeframe.Y1: timedelta(days=366),
}


def _needs_fetch(cached: list[OHLCVBar], timeframe: Timeframe) -> bool:
    if not cached:
        return True
    latest = max(b.ts for b in cached)
    if latest.tzinfo is None:
        latest = latest.replace(tzinfo=UTC)
    threshold = _TF_STALENESS.get(timeframe, timedelta(minutes=20))
    return (datetime.now(UTC) - latest) > threshold


def _needs_fetch_for_range(
    cached: list[OHLCVBar],
    timeframe: Timeframe,
    start: datetime,
    end: datetime,
    *,
    calendar: str | None = None,
) -> bool:
    """
    Decide whether an explicit range query should trigger a provider fetch.

    Historical ranges that are already covered in the local DB should not be
    considered "stale" just because their latest cached bar is old relative to
    the current wall clock. We only fall back to freshness logic when the range
    extends into the recent live window or coverage is obviously incomplete.
    """
    if not cached:
        return True

    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    if end.tzinfo is None:
        end = end.replace(tzinfo=UTC)

    threshold = _TF_STALENESS.get(timeframe, timedelta(minutes=20))
    range_is_historical = end <= (datetime.now(UTC) - threshold)
    assessment = assess_ohlcv_coverage(
        cached,
        timeframe,
        start,
        end,
        mode="historical" if range_is_historical else "latest",
        freshness_seconds=int(threshold.total_seconds()),
        calendar=calendar if calendar == "XNYS" else None,
    )
    return assessment.status.value != "ready"


async def _fetch_provider(
    db: AsyncSession,
    instrument: Instrument,
    timeframe: Timeframe,
    start: datetime,
    end: datetime,
    adjusted: bool,
    *,
    provider_name: str | None = None,
) -> list[OHLCVBar]:
    operation_cost_overrides = ohlcv_operation_cost_overrides(timeframe, start, end)
    identity_adjusted = adjusted and await instrument_has_identity_adjustment(db, instrument.id)
    execution = await execute_provider_call(
        db,
        ProviderCapability.PRICE_HISTORY,
        f"fetch_ohlcv:{timeframe.value}",
        instrument_id=instrument.id,
        provider_symbol=instrument.symbol,
        usage_identity=lambda provider_name: provider_symbol_for_instrument(
            instrument, provider_name
        ),
        operation_cost_overrides=operation_cost_overrides or None,
        provider_name=provider_name,
        adjusted=adjusted,
        history_start=start,
        invoke=lambda provider, _provider_symbol: provider.fetch_ohlcv(
            provider_symbol_for_instrument(instrument, provider.name),
            timeframe,
            start,
            end,
            adjusted=adjusted and not identity_adjusted,
            instrument_id=instrument.id,
            data_source_id=0,
        ),
        response_items=lambda result: len(result),
        treat_empty_as_failure=True,
    )
    if identity_adjusted:
        label_identity_adjusted(execution.result)
    provider_symbol = provider_symbol_for_instrument(instrument, execution.provider_name)
    bars = await _attach_provider_series(
        db,
        instrument,
        timeframe,
        adjusted,
        execution,
    )
    await _record_bar_observations(
        db,
        bars,
        data_source_id=execution.data_source.id,
        provider_symbol=provider_symbol,
    )
    await _touch_ohlcv_dataset_state(
        db,
        instrument,
        data_source_id=execution.data_source.id,
        timeframe=timeframe,
        adjusted=adjusted,
        bars=bars,
    )
    logger.info(
        "Fetched %d bars for %s %s via %s",
        len(bars),
        provider_symbol,
        timeframe.value,
        execution.provider_name,
    )
    return bars


def ohlcv_operation_cost_overrides(
    timeframe: Timeframe, start: datetime, end: datetime
) -> dict[str, int]:
    """Return the same reviewed per-provider estimates used for history calls."""

    alpaca_cost = estimate_ohlcv_request_count(timeframe, start, end)
    binance_cost = estimate_ohlcv_request_weight(timeframe, start, end)
    coinbase_cost = estimate_coinbase_ohlcv_request_count(timeframe, start, end)
    kraken_cost = estimate_kraken_ohlcv_request_count(timeframe, start, end)
    frankfurter_cost = estimate_frankfurter_ohlcv_request_count(timeframe, start, end)
    bitstamp_cost = estimate_bitstamp_ohlcv_request_count(timeframe, start, end)
    massive_cost = estimate_massive_ohlcv_request_count(timeframe, start, end)
    marketstack_cost = estimate_marketstack_ohlcv_request_count(timeframe, start, end)
    twelve_data_cost = estimate_twelve_data_ohlcv_request_count(timeframe, start, end)
    ibkr_cost = estimate_ibkr_ohlcv_request_count(timeframe, start, end)
    marketdata_app_cost = estimate_marketdata_app_ohlcv_credit_count(timeframe, start, end)
    fmp_cost = estimate_fmp_ohlcv_request_count(timeframe, start, end)
    tiingo_cost = estimate_tiingo_ohlcv_request_count(timeframe, start, end)
    return {
        **({"alpaca": alpaca_cost} if alpaca_cost is not None else {}),
        **({"binance": binance_cost} if binance_cost is not None else {}),
        **({"coinbase": coinbase_cost} if coinbase_cost is not None else {}),
        **({"kraken": kraken_cost} if kraken_cost is not None else {}),
        **({"frankfurter": frankfurter_cost} if frankfurter_cost is not None else {}),
        **({"bitstamp": bitstamp_cost} if bitstamp_cost is not None else {}),
        **({"massive": massive_cost} if massive_cost is not None else {}),
        **({"marketstack": marketstack_cost} if marketstack_cost is not None else {}),
        **({"twelve_data": twelve_data_cost} if twelve_data_cost is not None else {}),
        **({"ibkr": ibkr_cost} if ibkr_cost is not None else {}),
        **({"marketdata_app": marketdata_app_cost} if marketdata_app_cost is not None else {}),
        **({"fmp": fmp_cost} if fmp_cost is not None else {}),
        **({"tiingo": tiingo_cost} if tiingo_cost is not None else {}),
    }


async def _attach_provider_series(
    db: AsyncSession,
    instrument: Instrument,
    timeframe: Timeframe,
    adjusted: bool,
    execution: Any,
    *,
    bars: list[OHLCVBar] | None = None,
) -> list[OHLCVBar]:
    """Attach a deterministic canonical series to every provider bar result.

    Historical and latest-window fetches share the same persistence path. The
    helper keeps both paths from falling back to legacy ``NULL`` series IDs,
    which would otherwise be hidden once a default mapping is created.
    """

    provider_symbol = provider_symbol_for_instrument(instrument, execution.provider_name)
    bars = execution.result if bars is None else bars
    for bar in bars:
        bar.instrument_id = instrument.id
        bar.data_source_id = execution.data_source.id
    if not bars:
        return bars
    if any(bar.timeframe == Timeframe.D1 for bar in bars):
        normalize_d1_trade_dates(
            instrument,
            bars,
            provider_name=execution.provider_name,
            calendar=await _resolve_coverage_calendar(db, instrument),
        )

    grouped: dict[tuple[str, AdjustmentBasis, str, str], list[OHLCVBar]] = {}
    for bar in bars:
        try:
            basis_value = getattr(bar.adjustment_basis, "value", bar.adjustment_basis)
            adjustment_basis = AdjustmentBasis(str(basis_value))
        except ValueError:
            adjustment_basis = (
                AdjustmentBasis.PROVIDER_ADJUSTED if adjusted else AdjustmentBasis.RAW
            )
        session_code = str(bar.session or "regular").strip() or "regular"
        adjustment_version = str(bar.adjustment_version or "legacy")
        feed_scope = str((bar.provenance or {}).get("feed") or "provider_native")
        if execution.provider_name == "alpaca" and feed_scope == "sip":
            # SIP and IEX bars are one Alpaca stock series (same scope_key) so a
            # SIP re-fetch upserts over stored IEX rows instead of duplicating
            # them. The real feed stays in each bar's provenance.
            feed_scope = "iex"
        grouped.setdefault(
            (session_code, adjustment_basis, adjustment_version, feed_scope), []
        ).append(bar)

    for (
        session_code,
        adjustment_basis,
        adjustment_version,
        feed_scope,
    ), scoped_bars in grouped.items():
        series = await get_or_create_series(
            db,
            SeriesScope(
                instrument_id=instrument.id,
                data_source_id=execution.data_source.id,
                feed_scope=feed_scope,
                session_code=session_code,
                timeframe=timeframe.value,
                adjustment_basis=adjustment_basis,
                adjustment_version=adjustment_version,
            ),
            canonical=True,
            source_series_key=(
                f"{execution.provider_name}:{provider_symbol}:{timeframe.value}:"
                f"{feed_scope}:{session_code}:{adjustment_basis.value}:{adjustment_version}"
            ),
            provenance={
                "provider": execution.provider_name,
                "provider_symbol": provider_symbol,
                "feed_scope": feed_scope,
                "session": session_code,
                "timeframe": timeframe.value,
                "adjustment_basis": adjustment_basis.value,
                "adjustment_version": adjustment_version,
                "bar_count": len(scoped_bars),
            },
        )
        for bar in scoped_bars:
            bar.market_series_id = series.id
    return bars


async def fetch_ohlcv_latest(
    db: AsyncSession,
    instrument: Instrument,
    timeframe: Timeframe,
    limit: int,
    adjusted: bool = True,
    *,
    allow_provider_fetch: bool = True,
    redis: Any = None,
) -> list[OHLCVBar]:
    """Return the most recent ``limit`` bars with refresh coalescing."""
    return await _with_ohlcv_refresh_gate(
        instrument,
        timeframe,
        _EPOCH,
        None,
        adjusted,
        allow_provider_fetch=allow_provider_fetch,
        redis=redis,
        operation=lambda: _fetch_ohlcv_latest_impl(
            db,
            instrument,
            timeframe,
            limit,
            adjusted,
            allow_provider_fetch=allow_provider_fetch,
        ),
    )


async def _fetch_ohlcv_latest_impl(
    db: AsyncSession,
    instrument: Instrument,
    timeframe: Timeframe,
    limit: int,
    adjusted: bool = True,
    *,
    allow_provider_fetch: bool = True,
) -> list[OHLCVBar]:
    """Implementation for :func:`fetch_ohlcv_latest` after gate admission."""
    if instrument.is_synthetic:
        bars = await recompute_synthetic_ohlcv(db, instrument, timeframe)
        return bars[-limit:] if len(bars) > limit else bars
    await _acquire_database_refresh_lock(
        db,
        _ohlcv_refresh_lock_key(instrument, timeframe, _EPOCH, None, adjusted),
    )
    predicates = [
        OHLCVBar.instrument_id == instrument.id,
        OHLCVBar.timeframe == timeframe,
        OHLCVBar.is_adjusted == adjusted,
        _default_series_bar_condition(instrument.id, timeframe, adjusted),
    ]
    if _seeded_market_data():
        predicates.append(_e2e_fixture_bar_condition())
    stmt = select(OHLCVBar).where(and_(*predicates)).order_by(OHLCVBar.ts.desc()).limit(limit)
    rows = list((await db.execute(stmt)).scalars().all())
    rows.sort(key=lambda b: b.ts)  # return chronological order

    if _seeded_market_data():
        return rows

    if not allow_provider_fetch:
        return rows

    if not rows:
        # DB is cold — fetch the full recent window from the configured provider.
        new_bars = await _fetch_provider_latest(db, instrument, timeframe, limit, adjusted)
        if new_bars:
            try:
                await db.execute(
                    pg_insert(OHLCVBar).on_conflict_do_nothing(
                        index_elements=_OHLCV_CONFLICT_COLUMNS
                    ),
                    [_bar_as_dict(b) for b in new_bars],
                )
                await db.commit()
                rows = list((await db.execute(stmt)).scalars().all())
                rows.sort(key=lambda b: b.ts)
            except Exception as e:
                await db.rollback()
                logger.error(f"Failed to save bars: {e}")
    elif len(rows) < limit:
        # DB has a fresh but incomplete latest page. This can happen if an
        # earlier background fetch only inserted a small recent slice; without
        # this repair the frontend assumes those few bars are the full history.
        oldest_ts = min(b.ts for b in rows)
        if oldest_ts.tzinfo is None:
            oldest_ts = oldest_ts.replace(tzinfo=UTC)
        repair_start = await _latest_window_start(db, timeframe, limit)
        repair_end = oldest_ts - timedelta(seconds=1)
        if repair_end > repair_start:
            try:
                repair_bars = await _fetch_provider(
                    db,
                    instrument,
                    timeframe,
                    repair_start,
                    repair_end,
                    adjusted,
                )
            except ProviderNoDataError:
                repair_bars = []
            if repair_bars:
                try:
                    await db.execute(
                        pg_insert(OHLCVBar).on_conflict_do_update(
                            index_elements=_OHLCV_CONFLICT_COLUMNS,
                            set_={
                                "open": pg_insert(OHLCVBar).excluded.open,
                                "high": pg_insert(OHLCVBar).excluded.high,
                                "low": pg_insert(OHLCVBar).excluded.low,
                                "close": pg_insert(OHLCVBar).excluded.close,
                                "volume": pg_insert(OHLCVBar).excluded.volume,
                                "vwap": pg_insert(OHLCVBar).excluded.vwap,
                                "data_source_id": pg_insert(OHLCVBar).excluded.data_source_id,
                                "market_series_id": pg_insert(OHLCVBar).excluded.market_series_id,
                                "session": pg_insert(OHLCVBar).excluded.session,
                                "adjustment_basis": pg_insert(OHLCVBar).excluded.adjustment_basis,
                                "adjustment_version": pg_insert(
                                    OHLCVBar
                                ).excluded.adjustment_version,
                                "provenance": pg_insert(OHLCVBar).excluded.provenance,
                            },
                        ),
                        [_bar_as_dict(b) for b in repair_bars],
                    )
                    await db.commit()
                    rows = list((await db.execute(stmt)).scalars().all())
                    rows.sort(key=lambda b: b.ts)
                except Exception as e:
                    await db.rollback()
                    logger.error(f"Failed to repair incomplete latest bars: {e}")
    if rows and _needs_fetch(rows, timeframe):
        # DB has data but it's stale — fetch from the latest DB bar onwards
        latest_ts = max(b.ts for b in rows)
        if latest_ts.tzinfo is None:
            latest_ts = latest_ts.replace(tzinfo=UTC)
        try:
            new_bars = await _fetch_provider(
                db, instrument, timeframe, latest_ts, datetime.now(UTC), adjusted
            )
        except ProviderNoDataError:
            new_bars = []
        if new_bars:
            try:
                await db.execute(
                    pg_insert(OHLCVBar).on_conflict_do_update(
                        index_elements=_OHLCV_CONFLICT_COLUMNS,
                        set_={
                            "open": pg_insert(OHLCVBar).excluded.open,
                            "high": pg_insert(OHLCVBar).excluded.high,
                            "low": pg_insert(OHLCVBar).excluded.low,
                            "close": pg_insert(OHLCVBar).excluded.close,
                            "volume": pg_insert(OHLCVBar).excluded.volume,
                            "vwap": pg_insert(OHLCVBar).excluded.vwap,
                            "data_source_id": pg_insert(OHLCVBar).excluded.data_source_id,
                            "market_series_id": pg_insert(OHLCVBar).excluded.market_series_id,
                            "session": pg_insert(OHLCVBar).excluded.session,
                            "adjustment_basis": pg_insert(OHLCVBar).excluded.adjustment_basis,
                            "adjustment_version": pg_insert(OHLCVBar).excluded.adjustment_version,
                            "provenance": pg_insert(OHLCVBar).excluded.provenance,
                        },
                    ),
                    [_bar_as_dict(b) for b in new_bars],
                )
                await db.commit()
                rows = list((await db.execute(stmt)).scalars().all())
                rows.sort(key=lambda b: b.ts)
            except Exception as e:
                await db.rollback()
                logger.error(f"Failed to save refreshed bars: {e}")

    return rows


async def fetch_ohlcv_page_before(
    db: AsyncSession,
    instrument: Instrument,
    timeframe: Timeframe,
    before: datetime,
    limit: int,
    adjusted: bool = True,
    *,
    allow_provider_fetch: bool = True,
    redis: Any = None,
) -> list[OHLCVBar]:
    """Return up to ``limit`` bars strictly before ``before`` with coalescing."""
    return await _with_ohlcv_refresh_gate(
        instrument,
        timeframe,
        _EPOCH,
        before,
        adjusted,
        allow_provider_fetch=allow_provider_fetch,
        redis=redis,
        operation=lambda: _fetch_ohlcv_page_before_impl(
            db,
            instrument,
            timeframe,
            before,
            limit,
            adjusted,
            allow_provider_fetch=allow_provider_fetch,
        ),
    )


async def _fetch_ohlcv_page_before_impl(
    db: AsyncSession,
    instrument: Instrument,
    timeframe: Timeframe,
    before: datetime,
    limit: int,
    adjusted: bool = True,
    *,
    allow_provider_fetch: bool = True,
) -> list[OHLCVBar]:
    """Implementation for :func:`fetch_ohlcv_page_before` after gate admission."""
    if instrument.is_synthetic:
        from app.models.synthetic_constituent import SyntheticConstituent

        constituents_result = await db.execute(
            select(SyntheticConstituent).where(
                SyntheticConstituent.synthetic_instrument_id == instrument.id
            )
        )
        constituents = list(constituents_result.scalars().all())

        # Seed historical data for each constituent before `before`.
        # Mirrors the non-synthetic on-demand fetch path so that panning left
        # past the initial window works for expression instruments.
        for c in constituents:
            const_instr = await db.get(Instrument, c.constituent_instrument_id)
            if const_instr is not None and not const_instr.is_synthetic:
                await db.refresh(const_instr, ["listings"])
                await fetch_ohlcv_page_before(
                    db,
                    const_instr,
                    timeframe,
                    before,
                    limit,
                    adjusted,
                    allow_provider_fetch=allow_provider_fetch,
                )

        bars = await recompute_synthetic_ohlcv(db, instrument, timeframe)
        filtered = [b for b in bars if b.ts < before]
        return filtered[-limit:] if len(filtered) > limit else filtered

    await _acquire_database_refresh_lock(
        db,
        _ohlcv_refresh_lock_key(instrument, timeframe, _EPOCH, before, adjusted),
    )

    """
    DB-first: queries the local cache. If the DB has fewer rows than requested,
    falls back to a live provider fetch for the missing historical range
    (EPOCH → before), stores the results, then re-queries. This ensures
    pagination works correctly even when the background bulk fetch hasn't
    finished writing all historical bars yet.
    """
    predicates = [
        OHLCVBar.instrument_id == instrument.id,
        OHLCVBar.timeframe == timeframe,
        OHLCVBar.is_adjusted == adjusted,
        OHLCVBar.ts < before,
        _default_series_bar_condition(instrument.id, timeframe, adjusted),
    ]
    if _seeded_market_data():
        predicates.append(_e2e_fixture_bar_condition())
    stmt = select(OHLCVBar).where(and_(*predicates)).order_by(OHLCVBar.ts.desc()).limit(limit)
    rows = list((await db.execute(stmt)).scalars().all())

    if _seeded_market_data():
        rows.sort(key=lambda b: b.ts)
        return rows

    if not allow_provider_fetch:
        rows.sort(key=lambda b: b.ts)
        return rows

    if len(rows) < limit:
        # DB doesn't have enough older bars — repair only the missing older tail,
        # with a small overlap for weekends/late provider revisions. Never request
        # the entire epoch for a bounded pagination page.
        oldest_cached = min((row.ts for row in rows), default=None)
        missing_count = max(limit - len(rows), 1)
        repair_start = _historical_repair_start(before, timeframe, missing_count, oldest_cached)
        repair_end = _as_utc(oldest_cached) - timedelta(seconds=1) if oldest_cached else before
        try:
            fetched = await _fetch_provider(
                db, instrument, timeframe, repair_start, repair_end, adjusted
            )
        except ProviderNoDataError:
            fetched = []
        if fetched:
            try:
                await db.execute(
                    pg_insert(OHLCVBar).on_conflict_do_nothing(
                        index_elements=_OHLCV_CONFLICT_COLUMNS
                    ),
                    [_bar_as_dict(b) for b in fetched],
                )
                await db.commit()
            except Exception as e:
                await db.rollback()
                logger.error(f"fetch_ohlcv_page_before: failed to save bars: {e}")

            # Re-query so we return proper ORM objects and pick up any bars
            # written by the concurrent bulk fetch as well
            rows = list((await db.execute(stmt)).scalars().all())

    rows.sort(key=lambda b: b.ts)
    return rows


def _bar_scope_key(b: OHLCVBar) -> str:
    """Return the persisted conflict key for a scoped or legacy bar."""

    session = str(b.session or "regular").strip() or "regular"
    if b.market_series_id is None:
        return f"legacy:{session}"
    return f"series:{b.market_series_id}:{session}"


def _bar_as_dict(b: OHLCVBar) -> dict:
    return {
        "instrument_id": b.instrument_id,
        "data_source_id": b.data_source_id,
        "market_series_id": b.market_series_id,
        "timeframe": b.timeframe,
        "ts": b.ts,
        "session": b.session,
        "scope_key": _bar_scope_key(b),
        "open": b.open,
        "high": b.high,
        "low": b.low,
        "close": b.close,
        "volume": b.volume,
        "vwap": b.vwap,
        "is_adjusted": b.is_adjusted,
        "adjustment_basis": b.adjustment_basis,
        "adjustment_version": b.adjustment_version,
        "provenance": b.provenance,
    }


async def _fetch_provider_latest(
    db: AsyncSession,
    instrument: Instrument,
    timeframe: Timeframe,
    limit: int,
    adjusted: bool,
) -> list[OHLCVBar]:
    """Fetch approximately `limit` recent bars from the configured provider when DB is cold."""
    alpaca_cost = estimate_latest_ohlcv_request_count(timeframe, limit)
    binance_cost = estimate_latest_ohlcv_request_weight(timeframe, limit)
    coinbase_cost = estimate_coinbase_latest_ohlcv_request_count(timeframe, limit)
    kraken_cost = estimate_kraken_latest_ohlcv_request_count(timeframe, limit)
    frankfurter_cost = estimate_frankfurter_latest_ohlcv_request_count(timeframe, limit)
    bitstamp_cost = estimate_bitstamp_latest_ohlcv_request_count(timeframe, limit)
    massive_cost = estimate_massive_latest_ohlcv_request_count(timeframe, limit)
    marketstack_cost = estimate_marketstack_latest_ohlcv_request_count(timeframe, limit)
    twelve_data_cost = estimate_twelve_data_latest_ohlcv_request_count(timeframe, limit)
    ibkr_cost = estimate_ibkr_latest_ohlcv_request_count(timeframe, limit)
    marketdata_app_cost = estimate_marketdata_app_latest_ohlcv_credit_count(timeframe, limit)
    fmp_provider = get_provider("fmp")
    fmp_cost = estimate_fmp_ohlcv_request_count(
        timeframe,
        fmp_provider.latest_window_start(timeframe, limit),
        datetime.now(UTC),
    )
    tiingo_provider = get_provider("tiingo")
    tiingo_cost = estimate_tiingo_ohlcv_request_count(
        timeframe,
        tiingo_provider.latest_window_start(timeframe, limit),
        datetime.now(UTC),
    )
    operation_cost_overrides = {
        **({"alpaca": alpaca_cost} if alpaca_cost is not None else {}),
        **({"binance": binance_cost} if binance_cost is not None else {}),
        **({"coinbase": coinbase_cost} if coinbase_cost is not None else {}),
        **({"kraken": kraken_cost} if kraken_cost is not None else {}),
        **({"frankfurter": frankfurter_cost} if frankfurter_cost is not None else {}),
        **({"bitstamp": bitstamp_cost} if bitstamp_cost is not None else {}),
        **({"massive": massive_cost} if massive_cost is not None else {}),
        **({"marketstack": marketstack_cost} if marketstack_cost is not None else {}),
        **({"twelve_data": twelve_data_cost} if twelve_data_cost is not None else {}),
        **({"ibkr": ibkr_cost} if ibkr_cost is not None else {}),
        **({"marketdata_app": marketdata_app_cost} if marketdata_app_cost is not None else {}),
        **({"fmp": fmp_cost} if fmp_cost is not None else {}),
        **({"tiingo": tiingo_cost} if tiingo_cost is not None else {}),
    }

    def provider_history_start(provider_name: str) -> datetime:
        """Return the provider's actual latest-window start for bound admission."""

        return get_provider(provider_name).latest_window_start(timeframe, limit)

    identity_adjusted = adjusted and await instrument_has_identity_adjustment(db, instrument.id)
    execution = await execute_provider_call(
        db,
        ProviderCapability.PRICE_HISTORY,
        f"fetch_latest_ohlcv:{timeframe.value}",
        instrument_id=instrument.id,
        provider_symbol=instrument.symbol,
        usage_identity=lambda provider_name: provider_symbol_for_instrument(
            instrument, provider_name
        ),
        operation_cost_overrides=operation_cost_overrides or None,
        adjusted=adjusted,
        history_start=provider_history_start,
        invoke=lambda provider, _provider_symbol: provider.fetch_latest_ohlcv(
            provider_symbol_for_instrument(instrument, provider.name),
            timeframe,
            limit,
            adjusted=adjusted and not identity_adjusted,
            instrument_id=instrument.id,
            data_source_id=0,
        ),
        response_items=lambda result: len(result),
        treat_empty_as_failure=True,
    )
    if identity_adjusted:
        label_identity_adjusted(execution.result)
    bars = execution.result[-limit:] if len(execution.result) > limit else execution.result
    bars = await _attach_provider_series(
        db,
        instrument,
        timeframe,
        adjusted,
        execution,
        bars=bars,
    )
    provider_symbol = provider_symbol_for_instrument(instrument, execution.provider_name)
    await _record_bar_observations(
        db,
        bars,
        data_source_id=execution.data_source.id,
        provider_symbol=provider_symbol,
    )
    await _touch_ohlcv_dataset_state(
        db,
        instrument,
        data_source_id=execution.data_source.id,
        timeframe=timeframe,
        adjusted=adjusted,
        bars=bars,
    )
    return bars


async def get_current_price_async(
    db: AsyncSession,
    instrument: Instrument,
    *,
    redis: Any = None,
) -> float | None:
    cached = await _fresh_latest_price_from_cache(db, instrument)
    if cached is not None:
        return cached

    async def _refresh() -> float | None:
        # A waiter may have entered after the first worker persisted its
        # observation, so always re-check the cache while holding the gate.
        cached_inside_gate = await _fresh_latest_price_from_cache(db, instrument)
        if cached_inside_gate is not None:
            return cached_inside_gate
        execution = await execute_provider_call(
            db,
            ProviderCapability.LATEST_PRICE,
            "get_current_price",
            instrument_id=instrument.id,
            operation_cost_overrides={
                "ibkr": estimate_ibkr_current_price_request_count(
                    provider_symbol_for_instrument(instrument, "ibkr")
                )
            },
            usage_identity=lambda provider_name: provider_symbol_for_instrument(
                instrument, provider_name
            ),
            invoke=lambda provider, _provider_symbol: provider.get_current_price(
                provider_symbol_for_instrument(instrument, provider.name)
            ),
            response_items=lambda result: 1 if result is not None else 0,
            treat_empty_as_failure=True,
            capture_response_payloads=True,
        )
        provider_symbol = provider_symbol_for_instrument(instrument, execution.provider_name)
        await store_latest_price_snapshot(
            db,
            instrument_id=instrument.id,
            data_source_id=execution.data_source.id,
            provider_symbol=provider_symbol,
            price=execution.result,
            payload=(
                getattr(execution, "response_payloads", ())[-1]
                if getattr(execution, "response_payloads", ())
                else None
            ),
            payloads=getattr(execution, "response_payloads", ()) or None,
        )
        return execution.result

    return await _with_latest_price_refresh_gate(instrument, redis=redis, operation=_refresh)


def get_current_price(provider_symbol: str) -> float | None:
    raise RuntimeError("get_current_price() is no longer used; use get_current_price_async()")


async def search_provider_instruments_async(
    db: AsyncSession,
    query: str,
    *,
    source_outcomes: list[dict[str, Any]] | None = None,
) -> list[dict]:
    cached = await _fresh_search_from_cache(db, query, source_outcomes=source_outcomes)
    if cached is not None:
        return sorted(cached, key=lambda item: _search_priority(query, item))[:10]

    chain = await resolve_provider_chain(
        db,
        ProviderCapability.INSTRUMENT_SEARCH,
        operation="search_instruments",
        provider_symbol=query,
        # Provider runtime policies are seeded at application start and by the
        # operator API. A request-time whole-registry reconciliation here and
        # again for every candidate made a cold discovery wait on unrelated
        # provider rows before its first request-log entry.
        read_only=True,
    )
    merged: list[dict] = []
    seen: set[tuple[str, ...]] = set()
    for resolved in chain:
        try:
            execution = await execute_provider_call(
                db,
                ProviderCapability.INSTRUMENT_SEARCH,
                "search_instruments",
                provider_symbol=query,
                usage_identity=query,
                provider_name=resolved.provider_name,
                seed_runtime=False,
                invoke=lambda provider, _provider_symbol: provider.search_instruments(
                    query, limit=10
                ),
                response_items=lambda result: len(result),
                treat_empty_as_failure=False,
            )
        except Exception as exc:
            if source_outcomes is not None:
                if isinstance(exc, ProviderRequestScopeDeniedError):
                    status, reason_code = "held", exc.reason_code
                elif isinstance(exc, ProviderRateLimitError):
                    status, reason_code = "held", "provider_capacity_unavailable"
                elif isinstance(exc, ProviderQuotaAdmissionError):
                    status, reason_code = "held", "provider_quota_admission_denied"
                elif isinstance(exc, ProviderQuotaCoordinatorError):
                    status, reason_code = "held", "provider_quota_coordinator_unavailable"
                elif isinstance(exc, ProviderQuotaUnknownError):
                    status, reason_code = "held", "provider_quota_contract_unknown"
                elif isinstance(exc, ProviderNoDataError):
                    status, reason_code = "no_match", "no_provider_match"
                else:
                    status, reason_code = "failed", "provider_request_failed"
                source_outcomes.append(
                    {
                        "provider": resolved.provider_name,
                        "capability": ProviderCapability.INSTRUMENT_SEARCH.value,
                        "operation": "search_instruments",
                        "status": status,
                        "reason_code": reason_code,
                        "error_type": type(exc).__name__,
                        **(
                            {"retry_at": exc.retry_at}
                            if isinstance(exc, ProviderRateLimitError | ProviderQuotaAdmissionError)
                            and exc.retry_at is not None
                            else {}
                        ),
                    }
                )
            continue
        await store_search_snapshot(
            db,
            data_source_id=execution.data_source.id,
            query=query,
            results=execution.result,
        )
        for item in _search_results_from_payload(
            {
                "results": [
                    {
                        "symbol": result.symbol,
                        "name": result.name,
                        "exchange": result.exchange,
                        "instrument_type": result.instrument_type,
                    }
                    for result in execution.result
                ]
            },
            provider_name=execution.provider_name,
        ):
            symbol = item.get("symbol", "")
            if not symbol:
                continue
            dedupe_key = (
                (
                    "exact",
                    str(item.get("provider") or "").strip().lower(),
                    symbol,
                    str(item.get("exchange") or "").strip().upper(),
                )
                if symbol.strip().upper() == query.strip().upper()
                else ("symbol", symbol)
            )
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            merged.append(item)
        provider_results = [
            item for item in merged if item.get("provider") == execution.provider_name
        ]
        if source_outcomes is not None:
            source_outcomes.append(
                {
                    "provider": execution.provider_name,
                    "capability": ProviderCapability.INSTRUMENT_SEARCH.value,
                    "operation": "search_instruments",
                    "status": "returned" if provider_results else "no_match",
                    "reason_code": None if provider_results else "no_provider_match",
                    "result_count": len(provider_results),
                }
            )
    return sorted(merged, key=lambda item: _search_priority(query, item))[:10]


def search_provider_instruments(query: str) -> list[dict]:
    raise RuntimeError(
        "search_provider_instruments() is no longer used; use search_provider_instruments_async()"
    )


async def get_provider_profile_async(
    db: AsyncSession,
    provider_symbol: str,
    *,
    instrument_id: int | None = None,
    provider_name: str | None = None,
    persist: bool = True,
    raise_provider_errors: bool = False,
    required_profile_fields: tuple[str, ...] | list[str] = (),
):
    cached = await _fresh_profile_from_cache(
        db,
        instrument_id=instrument_id,
        provider_symbol=provider_symbol,
        provider_name=provider_name,
    )
    required_fields = tuple(
        dict.fromkeys(str(field).strip().lower() for field in required_profile_fields)
    )

    def profile_has_required_fields(profile: InstrumentProfile | None) -> bool:
        if profile is None:
            return False
        extra = profile.extra if isinstance(profile.extra, dict) else {}
        for field in required_fields:
            value = extra.get(field)
            if isinstance(value, str) and value.strip():
                continue
            sic_code = extra.get("sic_code")
            if (
                field == "industry"
                and profile.provider.strip().lower() == "massive"
                and isinstance(sic_code, str | int)
                and not isinstance(sic_code, bool)
                and str(sic_code).strip()
                and str(extra.get("sic_description") or "").strip()
            ):
                continue
            return False
        return True

    if cached is not None and profile_has_required_fields(cached):
        return cached

    if required_fields:
        # A fresh generic profile is not evidence for a field-specific request.
        # Walk only the normally admitted metadata chain, one provider at a
        # time, and stop at the first source that supplies the requested field.
        chain = await resolve_provider_chain(
            db,
            ProviderCapability.INSTRUMENT_METADATA,
            operation="get_instrument_profile",
            instrument_id=instrument_id,
            provider_symbol=provider_symbol,
        )
        providers = [
            item.provider_name
            for item in chain
            if provider_name is None or item.provider_name == provider_name
        ]
        if provider_name is not None and provider_name not in providers:
            providers = []
        last_profile = cached
        last_expected_error: Exception | None = None
        for candidate in providers:
            try:
                execution = await execute_provider_call(
                    db,
                    ProviderCapability.INSTRUMENT_METADATA,
                    "get_instrument_profile",
                    instrument_id=instrument_id,
                    provider_symbol=provider_symbol,
                    usage_identity=provider_symbol,
                    provider_name=candidate,
                    invoke=lambda provider, actual_symbol: provider.get_instrument_profile(
                        actual_symbol or provider_symbol
                    ),
                    response_items=lambda result: 1 if result is not None else 0,
                    treat_empty_as_failure=True,
                )
            except Exception as exc:
                from app.services.provider_quota_coordinator import (
                    ProviderQuotaAdmissionError,
                    ProviderQuotaCoordinatorError,
                )
                from app.services.provider_runtime import ProviderNoDataError

                if not isinstance(
                    exc,
                    ProviderNoDataError
                    | ProviderRateLimitError
                    | ProviderQuotaAdmissionError
                    | ProviderQuotaCoordinatorError
                    | ProviderNotConfiguredError,
                ):
                    raise
                last_expected_error = exc
                continue
            profile = execution.result
            if profile is None:
                continue
            last_profile = profile
            if persist:
                instrument = await db.get(Instrument, instrument_id) if instrument_id else None
                await ingest_provider_profile(db, profile, instrument=instrument)
            if profile_has_required_fields(profile):
                return profile
        if last_profile is not None:
            return last_profile
        if raise_provider_errors and last_expected_error is not None:
            raise last_expected_error
        return None
    try:
        execution = await execute_provider_call(
            db,
            ProviderCapability.INSTRUMENT_METADATA,
            "get_instrument_profile",
            instrument_id=instrument_id,
            provider_symbol=provider_symbol,
            usage_identity=provider_symbol,
            provider_name=provider_name,
            invoke=lambda provider, actual_symbol: provider.get_instrument_profile(
                actual_symbol or provider_symbol
            ),
            response_items=lambda result: 1 if result is not None else 0,
            treat_empty_as_failure=True,
        )
    except Exception:
        if raise_provider_errors:
            raise
        return None
    if not persist:
        return execution.result
    instrument = None
    if instrument_id is not None:
        instrument = await db.get(Instrument, instrument_id)
    await ingest_provider_profile(db, execution.result, instrument=instrument)
    return execution.result


def get_provider_instrument_info(provider_symbol: str) -> dict:
    raise RuntimeError(
        "get_provider_instrument_info() is no longer used; use get_provider_profile_async()"
    )
