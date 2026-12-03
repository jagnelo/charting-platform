import asyncio
import logging
import math
import re
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.auth.dependencies import get_current_user
from app.config import settings
from app.database import AsyncSessionLocal, get_db
from app.lib.time_utils import wire_datetime
from app.models.asset_class import AssetClass, InstrumentType
from app.models.data_source import DataSource
from app.models.etf_holdings import ETFHolding, ETFHoldingsRawArtifact, ETFHoldingsSnapshot
from app.models.exchange import Exchange
from app.models.instrument import EquityDetail, Instrument
from app.models.instrument_identity import (
    InstrumentIdentifier,
    InstrumentIdentifierType,
    InstrumentProviderSymbol,
)
from app.models.instrument_stats import InstrumentStats
from app.models.listing import InstrumentListing
from app.models.ohlcv import TIMEFRAME_SECONDS, OHLCVBar, Timeframe
from app.models.provider_observation import (
    InstrumentDatasetState,
    InstrumentIdentifierSnapshot,
    InstrumentProfileSnapshot,
    LatestPriceSnapshot,
)
from app.models.screener import ScreenerDefinition, ScreenerResult
from app.models.synthetic_constituent import SyntheticConstituent
from app.models.user import User
from app.models.watchlist import Watchlist, WatchlistItem
from app.providers import ensure_data_source
from app.providers.base import InstrumentProfile
from app.providers.errors import ProviderNotConfiguredError, ProviderResponseError
from app.schemas.instrument import (
    InstrumentMembership,
    InstrumentOut,
    InstrumentSearchResult,
    InstrumentSessionsOut,
    InstrumentSessionWindowOut,
)
from app.schemas.instrument_acquisition import (
    HistoryAcquisitionRequest,
    HistoryAcquisitionResponse,
    HistoryAvailabilityResponse,
    HistoryCoverageSlice,
    InstrumentAcquireRequest,
    InstrumentAcquireResponse,
    InstrumentAcquisitionSourceOutcome,
    InstrumentDiscoveryCandidate,
    InstrumentDiscoveryRequest,
    InstrumentDiscoveryResponse,
    QualifiedInstrumentIdentity,
)
from app.services.arq_pool import SHARED_POOL_CONNECT_TIMEOUT_SECONDS, get_shared_arq_pool
from app.services.bulk_fetch import get_fetch_progress
from app.services.evaluator_preflight import preflight_ohlcv
from app.services.exchange_catalog import normalize_exchange_mic
from app.services.expression_engine import (
    ExpressionError,
    extract_tickers,
    is_expression,
    normalize_expression,
)
from app.services.instrument_events import ensure_instrument_events_loaded
from app.services.instrument_mastering import (
    build_profile_snapshot_payload,
    ensure_external_identifier,
    ingest_provider_profile,
    reconcile_instrument_profile,
    reconcile_instrument_type_from_profile,
)
from app.services.market_data import (
    _coverage_calendar,
    _default_series_bar_condition,
    _is_recoverable_provider_gap,
    fetch_ohlcv,
    fetch_ohlcv_latest,
    get_provider_profile_async,
    ohlcv_operation_cost_overrides,
    search_provider_instruments_async,
)
from app.services.market_data_identity import (
    apply_domain_identity,
    apply_self_identifying_identity,
    choose_domain_key,
    has_self_identifying_identity,
    has_stable_external_identity,
    instrument_asset_class_name,
    make_domain_key,
)
from app.services.ohlcv_coverage import (
    assess_ohlcv_coverage,
    instrument_coverage_calendar,
    missing_range_slices,
)
from app.services.provider_quota_coordinator import (
    ProviderQuotaAdmissionError,
    ProviderQuotaCoordinatorError,
)
from app.services.provider_runtime import (
    ProviderCapability,
    ProviderNoDataError,
    ProviderQuotaUnknownError,
    ProviderRateLimitError,
    ProviderRequestScopeDeniedError,
    bind_explicit_provider_acquisition,
    execute_provider_call,
    list_provider_status,
    provider_history_bound_start,
    resolve_provider_chain,
)
from app.services.us_equity_sessions import EXTENDED_HOURS_MICS, session_windows_between

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/instruments", tags=["instruments"])


def _history_application_limit_reason(
    *,
    timeframe: Timeframe,
    start: datetime,
    end: datetime,
    cached_bars: list[OHLCVBar],
    calendar: str | None = None,
) -> str | None:
    """Apply explicit-request workload bounds, separate from provider quotas."""

    max_bars = max(1, int(settings.PROVIDER_ON_DEMAND_MAX_REQUESTED_BARS))
    intervals = math.ceil((end - start).total_seconds() / TIMEFRAME_SECONDS[timeframe])
    # Both boundaries are inclusive in the provider APIs, so reserve one
    # additional bar beyond the interval count when enforcing response size.
    if intervals + 1 > max_bars:
        return "application_requested_range_limit_exceeded"
    max_missing_slices = max(0, int(settings.PROVIDER_ON_DEMAND_MAX_MISSING_SLICES))
    if (
        len(missing_range_slices(cached_bars, timeframe, start, end, calendar=calendar))
        > max_missing_slices
    ):
        return "application_missing_slice_limit_exceeded"
    return None


# A symbol can be hydrated by several linked workstation tools at once.  Keep
# the one-to-one stats row creation serialized inside a worker, while the
# IntegrityError recovery below also handles requests landing on different
# workers/processes.
_52W_STATS_LOCKS: dict[int, asyncio.Lock] = {}


def _52w_stats_lock(instrument_id: int) -> asyncio.Lock:
    return _52W_STATS_LOCKS.setdefault(instrument_id, asyncio.Lock())


def _instrument_has_stable_identity(instrument: Instrument) -> bool:
    return has_stable_external_identity(instrument)


async def _held_provider_outcomes(
    db: AsyncSession, capability: ProviderCapability, operation: str
) -> list[InstrumentAcquisitionSourceOutcome]:
    """Return safe, non-secret admission reasons for the requested capability."""

    outcomes: list[InstrumentAcquisitionSourceOutcome] = []
    for row in await list_provider_status(db):
        if row.get("capability") != capability.value:
            continue
        if row.get("routing_eligible"):
            continue
        admission = row.get("entitlement_admission") or {}
        reason = (
            row.get("checkpoint_hold_reason")
            or admission.get("reason_code")
            or row.get("quota_state")
            or "provider_not_routable"
        )
        outcomes.append(
            InstrumentAcquisitionSourceOutcome(
                provider=str(row.get("provider") or "unknown"),
                capability=capability.value,
                operation=operation,
                status="held",
                reason_code=str(reason),
            )
        )
    return outcomes


async def _qualified_identity(
    db: AsyncSession,
    instrument: Instrument,
    provider_name: str | None = None,
    provider_symbol: str | None = None,
    provider_exchange_code: str | None = None,
) -> QualifiedInstrumentIdentity | None:
    # A crypto/FX spot pair is identified by its asset class and canonical
    # pair; it trades on many venues and its discovery listings carry no MIC.
    stable = _instrument_has_stable_identity(instrument)
    self_identifying = not stable and has_self_identifying_identity(
        instrument, await instrument_asset_class_name(db, instrument)
    )
    if not stable and not self_identifying:
        return None
    if provider_name is not None and not provider_symbol:
        return None
    listing_result = await db.execute(
        select(InstrumentListing, Exchange.mic)
        .outerjoin(Exchange, Exchange.id == InstrumentListing.exchange_id)
        .where(
            InstrumentListing.instrument_id == instrument.id,
            InstrumentListing.is_active.is_(True),
            InstrumentListing.is_primary.is_(True),
        )
        # A venue-less discovery listing must not hide the same instrument's
        # exchange-qualified primary listing.
        .order_by(Exchange.mic.is_(None), InstrumentListing.id)
    )
    listing, mic = listing_result.first() or (None, None)
    if listing is None or (not mic and not self_identifying):
        return None
    if provider_name is not None:
        binding = await db.execute(
            select(InstrumentProviderSymbol.id)
            .join(DataSource, DataSource.id == InstrumentProviderSymbol.data_source_id)
            .where(
                InstrumentProviderSymbol.instrument_id == instrument.id,
                InstrumentProviderSymbol.is_active.is_(True),
                DataSource.name == provider_name,
                *(
                    [InstrumentProviderSymbol.provider_symbol == provider_symbol]
                    if provider_symbol is not None
                    else []
                ),
                *(
                    [InstrumentProviderSymbol.provider_exchange_code == provider_exchange_code]
                    if provider_exchange_code is not None
                    else []
                ),
            )
        )
        if binding.scalar_one_or_none() is None:
            return None
    instrument_type = await db.get(InstrumentType, instrument.instrument_type_id)
    return QualifiedInstrumentIdentity(
        instrument_id=instrument.id,
        symbol=instrument.symbol,
        instrument_type=instrument_type.name if instrument_type is not None else None,
        identity_status=instrument.identity_status,
        domain_key=instrument.domain_key,
        primary_identifier_type=instrument.primary_identifier_type,
        primary_identifier_value=instrument.primary_identifier_value,
        primary_listing_mic=mic,
    )


def _preferred_symbol_owner(rows: list[Instrument]) -> Instrument | None:
    """Pick one row for a ticker that is not unique across canonical rows.

    ``Instrument.symbol`` is not unique: universe discovery can retain a
    quarantined row beside a resolved one for the same ticker. Prefer the only
    row with a stable external identity; otherwise fall back deterministically
    (active first, then oldest) instead of raising MultipleResultsFound.
    """

    if len(rows) <= 1:
        return rows[0] if rows else None
    stable = [row for row in rows if _instrument_has_stable_identity(row)]
    if len(stable) == 1:
        return stable[0]
    candidates = stable or rows
    return sorted(candidates, key=lambda row: (not row.is_active, row.id))[0]


async def _local_instrument_by_symbol(db: AsyncSession, symbol: str) -> Instrument | None:
    result = await db.execute(
        select(Instrument)
        .options(selectinload(Instrument.listings).selectinload(InstrumentListing.exchange))
        .where(Instrument.symbol == symbol.strip().upper(), Instrument.is_synthetic.is_(False))
        .order_by(Instrument.id)
    )
    return _preferred_symbol_owner(list(result.scalars().unique().all()))


async def _local_instrument_for_acquire(
    db: AsyncSession, symbol: str, instrument_id: int | None
) -> Instrument | None:
    """Return the exact requested canonical row, or a symbol-preferred one."""

    if instrument_id is None:
        return await _local_instrument_by_symbol(db, symbol)
    instrument = (
        await db.execute(
            select(Instrument)
            .options(selectinload(Instrument.listings).selectinload(InstrumentListing.exchange))
            .where(Instrument.id == instrument_id, Instrument.is_synthetic.is_(False))
        )
    ).scalar_one_or_none()
    if instrument is None or instrument.symbol.strip().upper() != symbol.strip().upper():
        # The row was renamed or removed since the child was queued; the
        # symbol is the durable request, so resolve it the ordinary way.
        return await _local_instrument_by_symbol(db, symbol)
    return instrument


def _search_result_priority(
    query: str, *, symbol: str, name: str, type_name: str
) -> tuple[int, int, int, int, int, int, int, str]:
    normalized = query.strip().upper()
    normalized_symbol = symbol.strip().upper()
    normalized_name = name.strip().upper()
    normalized_type = type_name.strip().upper()
    exact_symbol = 0 if normalized_symbol == normalized else 1
    exact_name = 0 if normalized_name == normalized else 1
    prefix_symbol = 0 if normalized and normalized_symbol.startswith(normalized) else 1
    contains_symbol = 0 if normalized and normalized in normalized_symbol else 1
    contains_name = 0 if normalized and normalized in normalized_name else 1

    if any(
        token in normalized_type for token in ("STOCK", "EQUITY", "ETF", "INDEX", "ADR", "FUND")
    ):
        type_penalty = 0
    elif "CRYPTO" in normalized_type:
        type_penalty = 1
    elif any(token in normalized_type for token in ("FOREX", "FUTURE", "BOND", "RATE", "MACRO")):
        type_penalty = 2
    elif any(token in normalized_type for token in ("OPTION", "WARRANT", "RIGHT")):
        type_penalty = 3
    else:
        type_penalty = 2

    return (
        exact_symbol,
        exact_name,
        prefix_symbol,
        contains_symbol,
        contains_name,
        type_penalty,
        len(normalized_symbol),
        normalized_symbol,
    )


def _parse_search_type_filter(types: str | None) -> set[str]:
    if not types:
        return set()
    return {item.strip().upper() for item in types.split(",") if item.strip()}


def _matches_search_type_filter(type_name: str, allowed_types: set[str]) -> bool:
    if not allowed_types:
        return True
    normalized = type_name.strip().upper()
    return any(allowed in normalized for allowed in allowed_types)


def _instrument_search_exchange(instrument: Instrument) -> str:
    """Return the canonical primary MIC for provider-neutral search results."""
    listings = [listing for listing in (instrument.listings or []) if listing.is_active]
    listings.sort(key=lambda listing: (not listing.is_primary, listing.id))
    for listing in listings:
        if listing.exchange and listing.exchange.mic:
            return listing.exchange.mic
    return instrument.equity_detail.exchange_mic if instrument.equity_detail else ""


@router.post("/discover", response_model=InstrumentDiscoveryResponse)
async def discover_instruments(
    body: InstrumentDiscoveryRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Search providers only for this explicit, authenticated request."""

    del current_user
    raw_outcomes: list[dict] = []
    with bind_explicit_provider_acquisition(
        request_id=body.request_id,
        operations=frozenset({(ProviderCapability.INSTRUMENT_SEARCH, "search_instruments")}),
        symbol=body.query,
    ):
        rows = await search_provider_instruments_async(db, body.query, source_outcomes=raw_outcomes)
    allowed_types = {value.strip().upper() for value in body.types if value.strip()}
    candidates = [
        InstrumentDiscoveryCandidate(
            symbol=str(row.get("symbol") or ""),
            name=str(row.get("name") or ""),
            exchange=str(row.get("exchange") or ""),
            type=str(row.get("type") or ""),
            provider=str(row.get("provider") or "unknown"),
        )
        for row in rows
        if row.get("symbol")
        and (
            not allowed_types
            or _matches_search_type_filter(str(row.get("type") or ""), allowed_types)
        )
    ]

    # The provider search endpoint is a bounded fuzzy page. For a ticker-shaped
    # local miss only, use at most one exact profile lookup from a provider that
    # participated in this admitted search. Do not expand pagination or create
    # canonical state: the returned profile is only a selectable candidate.
    query_symbol = _normalized_symbol_key(body.query)
    exact_candidate: InstrumentDiscoveryCandidate | None = None
    exact_search_rows = [
        row for row in rows if _normalized_symbol_key(row.get("symbol")) == query_symbol
    ]
    exact_search_has_listing_hint = any(
        str(row.get("exchange") or "").strip() for row in exact_search_rows
    )
    needs_exact_profile = not exact_search_rows or not exact_search_has_listing_hint
    weak_exact_search_providers = {
        str(row.get("provider") or "").strip().lower()
        for row in exact_search_rows
        if not str(row.get("exchange") or "").strip()
    }
    if needs_exact_profile and _is_ticker_shaped_query(query_symbol):
        searched_providers = list(
            dict.fromkeys(
                str(item.get("provider") or "").strip().lower()
                for item in raw_outcomes
                if item.get("capability") == ProviderCapability.INSTRUMENT_SEARCH.value
                and item.get("operation") == "search_instruments"
                and item.get("status") in {"returned", "no_match", "cache_hit"}
                and str(item.get("provider") or "").strip()
            )
        )
        if searched_providers:
            metadata_rows = [
                row
                for row in await list_provider_status(db)
                if row.get("capability") == ProviderCapability.INSTRUMENT_METADATA.value
                and str(row.get("provider") or "").strip().lower() in searched_providers
            ]
            metadata_by_provider = {
                str(row.get("provider") or "").strip().lower(): row for row in metadata_rows
            }
            # An exact issuer hint without an exchange is not a listing choice.
            # Prefer another participating metadata source that can provide an
            # exact listing/security identity; only try the issuer-hint source
            # itself when no such alternative is eligible. This remains one
            # bounded profile lookup and normal runtime admission is unchanged.
            profile_provider_order = [
                provider
                for provider in searched_providers
                if provider not in weak_exact_search_providers
            ] + [
                provider
                for provider in searched_providers
                if provider in weak_exact_search_providers
            ]
            selected_provider = next(
                (
                    provider
                    for provider in profile_provider_order
                    if (status := metadata_by_provider.get(provider))
                    and status.get("routing_eligible")
                ),
                None,
            )
            if selected_provider is None:
                for provider in searched_providers:
                    status = metadata_by_provider.get(provider)
                    admission = (status or {}).get("entitlement_admission") or {}
                    reason = (
                        (status or {}).get("checkpoint_hold_reason")
                        or admission.get("reason_code")
                        or (status or {}).get("quota_state")
                        or "provider_capability_not_routable"
                    )
                    raw_outcomes.append(
                        {
                            "provider": provider,
                            "capability": ProviderCapability.INSTRUMENT_METADATA.value,
                            "operation": "get_instrument_profile",
                            "status": "held",
                            "reason_code": str(reason),
                        }
                    )
            else:
                try:
                    with bind_explicit_provider_acquisition(
                        request_id=body.request_id,
                        operations=frozenset(
                            {
                                (
                                    ProviderCapability.INSTRUMENT_METADATA,
                                    "get_instrument_profile",
                                )
                            }
                        ),
                        symbol=query_symbol,
                        provider_names=frozenset({selected_provider}),
                    ):
                        execution = await execute_provider_call(
                            db,
                            ProviderCapability.INSTRUMENT_METADATA,
                            "get_instrument_profile",
                            provider_symbol=query_symbol,
                            usage_identity=query_symbol,
                            provider_name=selected_provider,
                            seed_runtime=False,
                            invoke=lambda provider, actual_symbol: provider.get_instrument_profile(
                                actual_symbol or query_symbol
                            ),
                            response_items=lambda result: 1 if result is not None else 0,
                            treat_empty_as_failure=True,
                        )
                except Exception as exc:
                    outcome_status, reason_code = _discovery_profile_error(exc)
                    profile = None
                    raw_outcomes.append(
                        _discovery_profile_outcome(
                            selected_provider,
                            outcome_status,
                            reason_code,
                            error_type=type(exc).__name__,
                            retry_at=getattr(exc, "retry_at", None),
                        )
                    )
                else:
                    profile = execution.result
                    exact_candidate, identity_valid = _exact_discovery_profile_candidate(
                        profile,
                        execution_provider=execution.provider_name,
                        selected_provider=selected_provider,
                        requested_symbol=query_symbol,
                        allowed_types=allowed_types,
                    )
                    if profile is None:
                        raw_outcomes.append(
                            _discovery_profile_outcome(
                                selected_provider,
                                "no_match",
                                "exact_profile_not_found",
                                result_count=0,
                            )
                        )
                    elif identity_valid:
                        raw_outcomes.append(
                            _discovery_profile_outcome(
                                selected_provider,
                                "returned" if exact_candidate is not None else "no_match",
                                None
                                if exact_candidate is not None
                                else "exact_profile_excluded_by_type_filter",
                                result_count=1,
                            )
                        )
                    else:
                        raw_outcomes.append(
                            _discovery_profile_outcome(
                                selected_provider,
                                "failed",
                                "exact_profile_identity_or_listing_mismatch",
                            )
                        )

    if exact_candidate is not None:
        candidates = [
            candidate
            for candidate in candidates
            if not (
                candidate.symbol.strip().upper() == query_symbol
                and candidate.provider.strip().lower() in weak_exact_search_providers
            )
        ]
        candidates.insert(0, exact_candidate)
    candidates = candidates[: body.limit]
    outcomes = [InstrumentAcquisitionSourceOutcome(**item) for item in raw_outcomes]
    if not candidates and not outcomes:
        outcomes = await _held_provider_outcomes(
            db, ProviderCapability.INSTRUMENT_SEARCH, "search_instruments"
        )
    if candidates:
        status = (
            "partial" if any(item.status in {"failed", "held"} for item in outcomes) else "complete"
        )
    elif (
        outcomes
        and any(item.status == "held" for item in outcomes)
        and all(item.status in {"held", "no_match"} for item in outcomes)
    ):
        status = "held"
    elif any(item.status == "no_match" for item in outcomes):
        status = "no_match"
    else:
        status = "unavailable"
    return InstrumentDiscoveryResponse(
        request_id=body.request_id,
        status=status,
        candidates=candidates,
        source_outcomes=outcomes,
    )


async def _retained_issuer_security_identifiers(
    db: AsyncSession,
    instrument: Instrument,
) -> dict[str, str]:
    """Return issuer identifiers only when active IDs match resolved holdings.

    ETF-held identifiers are a trusted fallback for an exact provider profile
    that omits a security key. They are not accepted from arbitrary sources or
    from unresolved/ambiguous holding evidence.
    """

    source_id = (
        await db.execute(select(DataSource.id).where(DataSource.name == "etf_holdings_internal"))
    ).scalar_one_or_none()
    if source_id is None:
        return {}

    allowed_types = {
        InstrumentIdentifierType.ISIN,
        InstrumentIdentifierType.CUSIP,
        InstrumentIdentifierType.SEDOL,
    }
    identifiers = (
        (
            await db.execute(
                select(InstrumentIdentifier).where(
                    InstrumentIdentifier.instrument_id == instrument.id,
                    InstrumentIdentifier.data_source_id == source_id,
                    InstrumentIdentifier.is_active.is_(True),
                    InstrumentIdentifier.identifier_type.in_(allowed_types),
                )
            )
        )
        .scalars()
        .all()
    )
    if not identifiers:
        return {}

    retained_rows = (
        await db.execute(
            select(ETFHolding, ETFHoldingsSnapshot, ETFHoldingsRawArtifact)
            .outerjoin(ETFHoldingsSnapshot, ETFHoldingsSnapshot.id == ETFHolding.snapshot_id)
            .outerjoin(
                ETFHoldingsRawArtifact,
                ETFHoldingsRawArtifact.id == ETFHoldingsSnapshot.source_artifact_id,
            )
            .where(
                ETFHolding.constituent_instrument_id == instrument.id,
                ETFHolding.is_resolved.is_(True),
                ETFHolding.row_type == "security",
                func.upper(func.trim(ETFHolding.reported_symbol))
                == instrument.symbol.strip().upper(),
            )
        )
    ).all()
    if not retained_rows:
        return {}

    verified_rows = []
    for row, snapshot, artifact in retained_rows:
        if snapshot is None or artifact is None:
            continue
        metadata = snapshot.extra_data if isinstance(snapshot.extra_data, dict) else {}
        legal = metadata.get("legal_metadata")
        completeness = (
            legal.get("native_composition_completeness_evidence")
            if isinstance(legal, dict)
            else None
        )
        artifact_hash = artifact.content_hash
        provenance = snapshot.provenance
        source_access = legal.get("source_access") if isinstance(legal, dict) else None
        source_provider = snapshot.source_provider.strip().lower()
        trusted_source_route = (
            provenance == "issuer_self_snapshotted_holdings"
            and isinstance(source_access, str)
            and source_access.startswith("issuer_public_")
        ) or (
            provenance == "spdr_native_daily_holdings_workbook"
            and source_access == "spdr_fund_scoped_daily_holdings_xlsx"
            and source_provider == "spdr"
        )
        if (
            not trusted_source_route
            or snapshot.source_quality != "self_snapshotted_holdings"
            or snapshot.completeness_status != "complete"
            or snapshot.source_artifact_id is None
            or snapshot.data_source_id != artifact.data_source_id
            or artifact.source_kind != snapshot.provenance
            or artifact.composition_date != snapshot.composition_date
            or artifact.source_url != snapshot.source_url
            or artifact.source_identifier != snapshot.source_identifier
            or artifact.parser_version != snapshot.parser_version
            or not isinstance(artifact_hash, str)
            or re.fullmatch(r"[0-9a-f]{64}", artifact_hash) is None
            or metadata.get("source_tier") != "issuer_native"
            or not isinstance(legal, dict)
            or not isinstance(completeness, dict)
            or completeness.get("status") != "complete"
            or completeness.get("verified") is not True
            or completeness.get("all_reported_rows_parsed") is not True
            or completeness.get("reported_rows") != snapshot.row_count
            or completeness.get("parsed_rows") != snapshot.row_count
            or snapshot.row_count <= 0
            or completeness.get("source_payload_hash") != artifact_hash
        ):
            continue
        verified_rows.append((row, snapshot, artifact))
    if not verified_rows:
        return {}

    issuer_values: dict[str, set[str]] = {"isin": set(), "cusip": set(), "sedol": set()}
    for holding, _, _ in verified_rows:
        for identifier_type in issuer_values:
            value = getattr(holding, identifier_type)
            if value and str(value).strip():
                issuer_values[identifier_type].add("".join(str(value).upper().split()))

    retained: dict[str, str] = {}
    for identifier in identifiers:
        identifier_type = identifier.identifier_type.value
        observed_values = issuer_values[identifier_type]
        normalized_value = "".join(identifier.identifier_value.upper().split())
        # A security identifier that disagrees across retained, resolved
        # holdings is ambiguous; do not choose whichever row happens to sort
        # first.
        if len(observed_values) != 1 or normalized_value not in observed_values:
            return {}
        retained[identifier_type] = identifier.identifier_value
    return retained


async def _fallback_exact_identity_profile(
    db: AsyncSession,
    *,
    request_id: str,
    symbol: str,
    rejected_provider: str | None,
    required_exchange: str | None,
    search_candidates: list[dict],
    existing: Instrument | None,
    required_currency: str | None = None,
) -> tuple[
    InstrumentProfile | None, str | None, str | None, list[InstrumentAcquisitionSourceOutcome]
]:
    """Try later admitted metadata sources when an exact profile lacks authority.

    Search results remain discovery hints. A fallback profile is accepted only
    when its own provider returns the exact ticker, the exact selected listing
    (when one is already selected), and a stable security identifier or
    previously verified retained issuer identifiers.
    """

    retained_identifiers = (
        await _retained_issuer_security_identifiers(db, existing) if existing is not None else {}
    )
    outcomes: list[InstrumentAcquisitionSourceOutcome] = []

    def outcome(provider: str, status: str, reason: str | None, error: Exception | None = None):
        outcomes.append(
            InstrumentAcquisitionSourceOutcome(
                provider=provider,
                capability=ProviderCapability.INSTRUMENT_METADATA.value,
                operation="get_instrument_profile",
                status=status,
                reason_code=reason,
                error_type=type(error).__name__ if error is not None else None,
                retry_at=getattr(error, "retry_at", None),
            )
        )

    with bind_explicit_provider_acquisition(
        request_id=request_id,
        operations=frozenset({(ProviderCapability.INSTRUMENT_METADATA, "get_instrument_profile")}),
        symbol=symbol,
    ):
        chain = await resolve_provider_chain(
            db,
            ProviderCapability.INSTRUMENT_METADATA,
            operation="get_instrument_profile",
            provider_symbol=symbol,
        )
    candidate_exchanges: dict[str, set[str]] = {}
    candidate_order: dict[str, int] = {}
    for candidate_row in search_candidates:
        if _normalized_symbol_key(candidate_row.get("symbol")) != symbol:
            continue
        candidate_provider = str(candidate_row.get("provider") or "").strip().lower()
        if not candidate_provider:
            continue
        candidate_order.setdefault(candidate_provider, len(candidate_order))
        candidate_exchange = str(candidate_row.get("exchange") or "").strip().upper()
        if candidate_exchange:
            candidate_exchanges.setdefault(candidate_provider, set()).add(candidate_exchange)

    # Search results are hints, not admission. Prefer exact-symbol providers
    # that actually contributed a candidate, but intersect them with the
    # normal metadata resolver chain below; execute_provider_call remains the
    # final quota/configuration/admission boundary.
    ordered_chain = sorted(
        chain,
        key=lambda item: candidate_order.get(
            str(item.provider_name or "").strip().lower(), len(candidate_order)
        ),
    )
    for resolved in ordered_chain:
        candidate = str(resolved.provider_name or "").strip().lower()
        if not candidate or candidate == str(rejected_provider or "").strip().lower():
            continue
        candidate_listing_exchanges = candidate_exchanges.get(candidate)
        try:
            with bind_explicit_provider_acquisition(
                request_id=request_id,
                operations=frozenset(
                    {(ProviderCapability.INSTRUMENT_METADATA, "get_instrument_profile")}
                ),
                symbol=symbol,
                provider_names=frozenset({candidate}),
            ):
                execution = await execute_provider_call(
                    db,
                    ProviderCapability.INSTRUMENT_METADATA,
                    "get_instrument_profile",
                    provider_symbol=symbol,
                    usage_identity=symbol,
                    provider_name=candidate,
                    invoke=lambda provider, actual_symbol: provider.get_instrument_profile(
                        actual_symbol or symbol
                    ),
                    response_items=lambda result: 1 if result is not None else 0,
                    treat_empty_as_failure=True,
                )
        except (
            ProviderRequestScopeDeniedError,
            ProviderRateLimitError,
            ProviderQuotaAdmissionError,
            ProviderQuotaCoordinatorError,
            ProviderQuotaUnknownError,
            ProviderNoDataError,
            ProviderNotConfiguredError,
            ProviderResponseError,
        ) as exc:
            status, reason = _provider_profile_lookup_error(exc)
            outcome(candidate, status, reason, exc)
            continue
        except RuntimeError as exc:
            if not _is_recoverable_provider_gap(exc):
                raise
            status, reason = _provider_profile_lookup_error(exc)
            outcome(candidate, status, reason, exc)
            continue

        profile = execution.result
        profile_ids = (
            {
                str(
                    getattr(item.identifier_type, "value", item.identifier_type)
                ).lower(): item.identifier_value
                for item in (profile.identifiers or [])
            }
            if profile is not None
            else {}
        )
        exact_symbol_listings = (
            [
                listing
                for listing in (profile.listings or [])
                if _normalized_symbol_key(listing.provider_symbol) == symbol
                and bool(str(listing.exchange_code or "").strip())
                and (
                    not required_exchange
                    or str(listing.exchange_code or "").strip().upper()
                    == required_exchange.strip().upper()
                )
                and (
                    not candidate_listing_exchanges
                    or str(listing.exchange_code or "").strip().upper()
                    in candidate_listing_exchanges
                )
            ]
            if profile is not None
            else []
        )
        listings = (
            [
                listing
                for listing in exact_symbol_listings
                if (
                    not required_currency
                    or not str(profile.currency or "").strip()
                    or str(profile.currency).strip().upper() == required_currency.strip().upper()
                )
                and (
                    not required_currency
                    or not str(listing.currency or "").strip()
                    or str(listing.currency).strip().upper() == required_currency.strip().upper()
                )
            ]
            if profile is not None
            else []
        )
        if profile is None:
            outcome(candidate, "no_match", "exact_profile_not_found")
            continue
        if (
            str(profile.provider or "").strip().lower() != candidate
            or (profile.canonical_symbol or "").strip().upper() != symbol
        ):
            outcome(candidate, "failed", "provider_profile_unavailable_or_mismatched")
            continue
        if not listings:
            currency_conflict = bool(
                exact_symbol_listings
                and required_currency
                and all(
                    (
                        str(profile.currency or "").strip()
                        and str(profile.currency).strip().upper()
                        != required_currency.strip().upper()
                    )
                    or (
                        str(listing.currency or "").strip()
                        and str(listing.currency).strip().upper()
                        != required_currency.strip().upper()
                    )
                    for listing in exact_symbol_listings
                )
            )
            outcome(
                candidate,
                "no_match",
                "provider_profile_currency_mismatch"
                if currency_conflict
                else "provider_profile_listing_mismatch"
                if profile.listings
                else "stable_identity_or_listing_authority_missing",
            )
            continue
        if not choose_domain_key(profile_ids) and not choose_domain_key(retained_identifiers):
            outcome(candidate, "no_match", "stable_identity_or_listing_authority_missing")
            continue
        listing = next((item for item in listings if item.is_primary), listings[0])
        exchange = str(listing.exchange_code or profile.exchange or "").strip().upper() or None
        outcome(candidate, "attempted", None)
        return profile, candidate, exchange, outcomes
    return None, None, None, outcomes


@router.post("/acquire", response_model=InstrumentAcquireResponse)
async def acquire_instrument(
    body: InstrumentAcquireRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Resolve one selected provider candidate; never starts legacy bulk work."""

    del current_user
    symbol = body.symbol.strip().upper()
    existing = await _local_instrument_for_acquire(db, symbol, body.instrument_id)
    if existing is not None and body.provider_candidate is None:
        # A previously resolved row may predate support for a provider's
        # explicit security-type code. Reconcile from retained profile
        # snapshots only; this path makes no additional provider request and
        # leaves canonical identity and lineage untouched.
        retained_profile = await reconcile_instrument_profile(db, existing)
        if retained_profile is not None and retained_profile.quote_type:
            await reconcile_instrument_type_from_profile(db, existing, retained_profile)
            await db.commit()
        if not existing.domain_key and await apply_self_identifying_identity(
            db, existing, provider_name="instrument_acquire", record_conflict=False
        ):
            # A crypto/FX spot pair is resolved from its canonical symbol with
            # no provider request; every other asset class is unaffected.
            await db.commit()
        identity = await _qualified_identity(db, existing)
        if identity is not None:
            return InstrumentAcquireResponse(
                request_id=body.request_id, status="resolved", instrument=identity
            )

    selected_provider = (
        body.provider_candidate.provider.strip().lower()
        if body.provider_candidate is not None
        else None
    )
    raw_outcomes: list[dict] = []
    with bind_explicit_provider_acquisition(
        request_id=body.request_id,
        operations=frozenset({(ProviderCapability.INSTRUMENT_SEARCH, "search_instruments")}),
        symbol=symbol,
        provider_names=frozenset({selected_provider}) if selected_provider else None,
    ):
        candidates = await search_provider_instruments_async(
            db, symbol, source_outcomes=raw_outcomes
        )
    outcomes = [InstrumentAcquisitionSourceOutcome(**item) for item in raw_outcomes]
    matched = next(
        (
            row
            for row in candidates
            if _normalized_symbol_key(row.get("symbol")) == symbol
            and (
                selected_provider is None
                or str(row.get("provider") or "").strip().lower() == selected_provider
            )
            and (
                body.provider_candidate is None
                or not body.provider_candidate.exchange
                or str(row.get("exchange") or "").strip().upper()
                == body.provider_candidate.exchange.strip().upper()
            )
        ),
        None,
    )
    profile: InstrumentProfile | None = None
    profile_outcome: InstrumentAcquisitionSourceOutcome
    matched_profile_error: Exception | None = None
    exact_exchange_code: str | None = None
    if matched is None:
        if not outcomes:
            outcomes = await _held_provider_outcomes(
                db, ProviderCapability.INSTRUMENT_SEARCH, "search_instruments"
            )
        if outcomes and all(item.status == "held" for item in outcomes):
            return InstrumentAcquireResponse(
                request_id=body.request_id,
                status="held",
                reason_code="candidate_not_found_or_not_admitted",
                source_outcomes=outcomes,
            )

        # Provider search is a bounded fuzzy catalogue.  If its first page
        # omits the requested ticker, use the provider's existing exact
        # single-symbol profile contract rather than expanding pagination or
        # accepting a fuzzy candidate.  The normal metadata resolver and
        # execute_provider_call still enforce review, entitlement, quota and
        # physical-request accounting.  A selected candidate, when present,
        # keeps this exact lookup bound to that same provider.
        provider_names = frozenset({selected_provider}) if selected_provider else None
        profile_status = [
            row
            for row in await list_provider_status(db)
            if row.get("capability") == ProviderCapability.INSTRUMENT_METADATA.value
            and (selected_provider is None or row.get("provider") == selected_provider)
        ]
        if profile_status and all(not row.get("routing_eligible") for row in profile_status):
            held_profiles = await _held_provider_outcomes(
                db,
                ProviderCapability.INSTRUMENT_METADATA,
                "get_instrument_profile",
            )
            if selected_provider is not None:
                held_profiles = [
                    item for item in held_profiles if item.provider == selected_provider
                ]
            if held_profiles:
                outcomes.extend(held_profiles)
                return InstrumentAcquireResponse(
                    request_id=body.request_id,
                    status="held",
                    reason_code="exact_profile_not_admitted",
                    source_outcomes=outcomes,
                )
        with bind_explicit_provider_acquisition(
            request_id=body.request_id,
            operations=frozenset(
                {(ProviderCapability.INSTRUMENT_METADATA, "get_instrument_profile")}
            ),
            symbol=symbol,
            provider_names=provider_names,
        ):

            def _held_exact_profile_response(reason_code: str, error: Exception):
                held_outcome = InstrumentAcquisitionSourceOutcome(
                    provider=selected_provider or "provider_chain",
                    capability=ProviderCapability.INSTRUMENT_METADATA.value,
                    operation="get_instrument_profile",
                    status="held",
                    reason_code=reason_code,
                    error_type=type(error).__name__,
                    retry_at=getattr(error, "retry_at", None),
                )
                outcomes.append(held_outcome)
                return InstrumentAcquireResponse(
                    request_id=body.request_id,
                    status="held",
                    reason_code=reason_code,
                    source_outcomes=outcomes,
                )

            try:
                exact_profile = await execute_provider_call(
                    db,
                    ProviderCapability.INSTRUMENT_METADATA,
                    "get_instrument_profile",
                    provider_symbol=symbol,
                    usage_identity=symbol,
                    provider_name=selected_provider,
                    invoke=lambda provider, actual_symbol: provider.get_instrument_profile(
                        actual_symbol or symbol
                    ),
                    response_items=lambda result: 1 if result is not None else 0,
                    treat_empty_as_failure=True,
                )
            except ProviderRequestScopeDeniedError as exc:
                return _held_exact_profile_response(exc.reason_code, exc)
            except ProviderRateLimitError as exc:
                return _held_exact_profile_response("provider_capacity_unavailable", exc)
            except ProviderQuotaAdmissionError as exc:
                return _held_exact_profile_response("provider_quota_admission_denied", exc)
            except ProviderQuotaCoordinatorError as exc:
                return _held_exact_profile_response("provider_quota_coordinator_unavailable", exc)
            except ProviderQuotaUnknownError as exc:
                return _held_exact_profile_response("provider_quota_contract_unknown", exc)
            except ProviderNoDataError:
                exact_profile = None
            except Exception as exc:
                profile_outcome = InstrumentAcquisitionSourceOutcome(
                    provider=selected_provider or "provider_chain",
                    capability=ProviderCapability.INSTRUMENT_METADATA.value,
                    operation="get_instrument_profile",
                    status="failed",
                    reason_code="exact_symbol_profile_lookup_failed",
                    error_type=type(exc).__name__,
                )
                outcomes.append(profile_outcome)
                return InstrumentAcquireResponse(
                    request_id=body.request_id,
                    status="failed",
                    reason_code=profile_outcome.reason_code,
                    source_outcomes=outcomes,
                )
        profile = exact_profile.result if exact_profile is not None else None
        provider_name = exact_profile.provider_name if exact_profile is not None else None
        provider_symbol = symbol
        profile_outcome = InstrumentAcquisitionSourceOutcome(
            provider=provider_name or selected_provider or "provider_chain",
            capability=ProviderCapability.INSTRUMENT_METADATA.value,
            operation="get_instrument_profile",
            status="attempted" if profile is not None else "no_match",
            reason_code=None if profile is not None else "exact_symbol_profile_not_found",
        )
        if profile is None:
            outcomes.append(profile_outcome)
            return InstrumentAcquireResponse(
                request_id=body.request_id,
                status="no_match",
                reason_code="exact_symbol_profile_not_found",
                source_outcomes=outcomes,
            )
        if selected_provider is not None and provider_name != selected_provider:
            profile_outcome.status = "failed"
            profile_outcome.reason_code = "exact_profile_provider_mismatch"
            outcomes.append(profile_outcome)
            return InstrumentAcquireResponse(
                request_id=body.request_id,
                status="identity_conflict",
                reason_code=profile_outcome.reason_code,
                source_outcomes=outcomes,
            )
        if profile.provider.strip().lower() != provider_name:
            profile_outcome.status = "failed"
            profile_outcome.reason_code = "exact_profile_provider_mismatch"
            outcomes.append(profile_outcome)
            return InstrumentAcquireResponse(
                request_id=body.request_id,
                status="identity_conflict",
                reason_code=profile_outcome.reason_code,
                source_outcomes=outcomes,
            )
        requested_exchange = (
            body.provider_candidate.exchange.strip().upper()
            if body.provider_candidate is not None and body.provider_candidate.exchange
            else None
        )
        if requested_exchange is not None and not any(
            _normalized_symbol_key(listing.provider_symbol) == symbol
            and str(listing.exchange_code or "").strip().upper() == requested_exchange
            for listing in (profile.listings or [])
        ):
            profile_outcome.status = "failed"
            profile_outcome.reason_code = "exact_profile_listing_mismatch"
            outcomes.append(profile_outcome)
            return InstrumentAcquireResponse(
                request_id=body.request_id,
                status="identity_conflict",
                reason_code=profile_outcome.reason_code,
                source_outcomes=outcomes,
            )
        exact_exchange_code = requested_exchange or str(profile.exchange or "").strip() or None
    else:
        provider_name = str(matched.get("provider") or "").strip().lower()
        provider_symbol = str(matched.get("symbol") or "").strip()
        exact_exchange_code = str(matched.get("exchange") or "").strip() or None
        with bind_explicit_provider_acquisition(
            request_id=body.request_id,
            operations=frozenset(
                {(ProviderCapability.INSTRUMENT_METADATA, "get_instrument_profile")}
            ),
            symbol=provider_symbol,
            provider_names=frozenset({provider_name}),
        ):
            try:
                profile = await get_provider_profile_async(
                    db,
                    provider_symbol,
                    provider_name=provider_name,
                    persist=False,
                    raise_provider_errors=True,
                )
            except Exception as exc:
                outcome_status, reason_code = _provider_profile_lookup_error(exc)
                error_type = type(exc).__name__
                retry_at = getattr(exc, "retry_at", None)
                if outcome_status == "failed":
                    logger.warning(
                        "Selected provider profile lookup failed",
                        extra={
                            "request_id": body.request_id,
                            "provider": provider_name,
                            "symbol": provider_symbol,
                            "error_type": error_type,
                        },
                    )
                profile_outcome = InstrumentAcquisitionSourceOutcome(
                    provider=provider_name,
                    capability=ProviderCapability.INSTRUMENT_METADATA.value,
                    operation="get_instrument_profile",
                    status=outcome_status,
                    reason_code=reason_code,
                    error_type=error_type,
                    retry_at=retry_at,
                )
                outcomes.append(profile_outcome)
                if not _is_expected_profile_source_failure(exc):
                    return InstrumentAcquireResponse(
                        request_id=body.request_id,
                        status=outcome_status,
                        reason_code=reason_code,
                        source_outcomes=outcomes,
                    )
                matched_profile_error = exc
        if matched_profile_error is None:
            profile_outcome = InstrumentAcquisitionSourceOutcome(
                provider=provider_name,
                capability=ProviderCapability.INSTRUMENT_METADATA.value,
                operation="get_instrument_profile",
                status="attempted" if profile is not None else "no_match",
                reason_code="exact_profile_not_found" if profile is None else None,
            )
            if profile is None:
                outcomes.append(profile_outcome)

    # A fuzzy/exact search row selects an exact symbol/listing hint, but a
    # source-specific metadata failure or no-match must not make that provider
    # the only identity authority. Try the normally resolved exact-symbol
    # alternatives while keeping the selected exchange/currency, if known.
    if matched is not None and profile is None:
        if matched_profile_error is None:
            failure_status, failure_reason = "no_match", "exact_profile_not_found"
        else:
            failure_status, failure_reason = _provider_profile_lookup_error(matched_profile_error)
        if body.provider_candidate is not None and body.provider_candidate.exchange:
            # A user-selected exchange-qualified row is an explicit listing
            # choice. Keep the failed source outcome and let the user choose a
            # different listing rather than silently changing that choice.
            return InstrumentAcquireResponse(
                request_id=body.request_id,
                status=failure_status,
                reason_code=failure_reason,
                source_outcomes=outcomes,
            )
        (
            fallback_profile,
            fallback_provider,
            fallback_exchange,
            fallback_outcomes,
        ) = await _fallback_exact_identity_profile(
            db,
            request_id=body.request_id,
            symbol=symbol,
            rejected_provider=provider_name,
            required_exchange=exact_exchange_code,
            required_currency=str(matched.get("currency") or "").strip() or None,
            search_candidates=candidates,
            existing=existing,
        )
        outcomes.extend(fallback_outcomes)
        if fallback_profile is not None:
            profile = fallback_profile
            provider_name = fallback_provider
            provider_symbol = symbol
            exact_exchange_code = fallback_exchange
            profile_outcome = InstrumentAcquisitionSourceOutcome(
                provider=provider_name or "provider_chain",
                capability=ProviderCapability.INSTRUMENT_METADATA.value,
                operation="get_instrument_profile",
                status="attempted",
            )
        elif any(item.status == "held" for item in fallback_outcomes):
            return InstrumentAcquireResponse(
                request_id=body.request_id,
                status="held",
                reason_code="exact_profile_not_admitted",
                source_outcomes=outcomes,
            )
        else:
            return InstrumentAcquireResponse(
                request_id=body.request_id,
                status=failure_status,
                reason_code=failure_reason,
                source_outcomes=outcomes,
            )
    profile_listings = (
        [
            listing
            for listing in (profile.listings or [])
            if _normalized_symbol_key(listing.provider_symbol) == provider_symbol
        ]
        if profile is not None
        else []
    )
    requested_exchange_code = (
        body.provider_candidate.exchange.strip().upper()
        if body.provider_candidate is not None and body.provider_candidate.exchange
        else exact_exchange_code.strip().upper()
        if exact_exchange_code
        else None
    )
    profile_identifiers = (
        {
            str(
                getattr(item.identifier_type, "value", item.identifier_type)
            ).lower(): item.identifier_value
            for item in (profile.identifiers or [])
        }
        if profile is not None
        else {}
    )
    retained_for_fallback = {}
    if not choose_domain_key(profile_identifiers) and existing is not None:
        retained_for_fallback = await _retained_issuer_security_identifiers(db, existing)
    profile_has_listing = (
        any(
            _normalized_symbol_key(listing.provider_symbol) == symbol
            and (
                requested_exchange_code is None
                or str(listing.exchange_code or "").strip().upper() == requested_exchange_code
            )
            for listing in (profile.listings or [])
        )
        if profile is not None
        else False
    )
    profile_has_stable_identity = bool(
        choose_domain_key(profile_identifiers) or choose_domain_key(retained_for_fallback)
    )
    exchange_was_explicitly_selected = bool(
        body.provider_candidate is not None and body.provider_candidate.exchange
    )
    weak_selected_issuer_hint = bool(
        selected_provider is not None
        and not exchange_was_explicitly_selected
        and not profile_has_listing
        and not profile_has_stable_identity
    )
    if (
        (selected_provider is None or weak_selected_issuer_hint)
        and profile is not None
        and _profile_exact_match(profile, symbol)
        and (not profile_has_listing or not profile_has_stable_identity)
    ):
        profile_outcome.status = "no_match"
        profile_outcome.reason_code = (
            "provider_profile_listing_mismatch"
            if not profile_has_listing and profile.listings
            else "stable_identity_or_listing_authority_missing"
        )
        outcomes.append(profile_outcome)
        (
            fallback_profile,
            fallback_provider,
            fallback_exchange,
            fallback_outcomes,
        ) = await _fallback_exact_identity_profile(
            db,
            request_id=body.request_id,
            symbol=symbol,
            rejected_provider=provider_name,
            required_exchange=requested_exchange_code,
            required_currency=str(profile.currency or "").strip() or None,
            search_candidates=candidates,
            existing=existing,
        )
        outcomes.extend(fallback_outcomes)
        if fallback_profile is not None:
            profile = fallback_profile
            provider_name = fallback_provider
            exact_exchange_code = fallback_exchange
            requested_exchange_code = fallback_exchange
            profile_outcome = InstrumentAcquisitionSourceOutcome(
                provider=provider_name,
                capability=ProviderCapability.INSTRUMENT_METADATA.value,
                operation="get_instrument_profile",
                status="attempted",
            )
            profile_listings = [
                listing
                for listing in (profile.listings or [])
                if _normalized_symbol_key(listing.provider_symbol) == symbol
            ]
        elif any(item.status == "held" for item in fallback_outcomes):
            return InstrumentAcquireResponse(
                request_id=body.request_id,
                status="held",
                reason_code="exact_profile_not_admitted",
                source_outcomes=outcomes,
            )
    if profile is None:
        profile_outcome.status = "no_match"
        profile_outcome.reason_code = "exact_profile_not_found"
        if profile_outcome not in outcomes:
            outcomes.append(profile_outcome)
        return InstrumentAcquireResponse(
            request_id=body.request_id,
            status="no_match",
            reason_code=profile_outcome.reason_code,
            source_outcomes=outcomes,
        )
    if not _profile_exact_match(profile, symbol):
        profile_outcome.status = "failed"
        profile_outcome.reason_code = "provider_profile_unavailable_or_mismatched"
        outcomes.append(profile_outcome)
        return InstrumentAcquireResponse(
            request_id=body.request_id,
            status="failed",
            reason_code=profile_outcome.reason_code,
            source_outcomes=outcomes,
        )
    if not profile_listings:
        profile_outcome.status = "no_match"
        profile_outcome.reason_code = (
            "provider_profile_listing_mismatch"
            if profile.listings
            else "stable_identity_or_listing_authority_missing"
        )
        outcomes.append(profile_outcome)
        return InstrumentAcquireResponse(
            request_id=body.request_id,
            status="identity_conflict",
            reason_code=profile_outcome.reason_code,
            source_outcomes=outcomes,
        )
    if (
        profile is not None
        and profile.listings
        and (
            not profile_listings
            or requested_exchange_code is not None
            and not any(
                str(listing.exchange_code or "").strip().upper() == requested_exchange_code
                for listing in profile_listings
            )
        )
    ):
        profile_outcome.status = "failed"
        profile_outcome.reason_code = "provider_profile_listing_mismatch"
        outcomes.append(profile_outcome)
        return InstrumentAcquireResponse(
            request_id=body.request_id,
            status="identity_conflict",
            reason_code=profile_outcome.reason_code,
            source_outcomes=outcomes,
        )
    if exact_exchange_code is None:
        primary_profile_listing = next(
            (listing for listing in profile_listings if listing.is_primary), profile_listings[0]
        )
        exact_exchange_code = primary_profile_listing.exchange_code
    profile_identifier_values = {
        str(
            getattr(item.identifier_type, "value", item.identifier_type)
        ).lower(): item.identifier_value
        for item in profile.identifiers
    }
    retained_identifier_values = (
        await _retained_issuer_security_identifiers(db, existing) if existing is not None else {}
    )
    for identifier_type in profile_identifier_values.keys() & retained_identifier_values.keys():
        if "".join(str(profile_identifier_values[identifier_type]).upper().split()) != "".join(
            retained_identifier_values[identifier_type].upper().split()
        ):
            profile_outcome.status = "failed"
            profile_outcome.reason_code = "existing_placeholder_identity_conflict"
            outcomes.append(profile_outcome)
            return InstrumentAcquireResponse(
                request_id=body.request_id,
                status="identity_conflict",
                reason_code=profile_outcome.reason_code,
                source_outcomes=outcomes,
            )
    identity_identifier_values = {**retained_identifier_values, **profile_identifier_values}
    profile_domain_key = choose_domain_key(profile_identifier_values) or choose_domain_key(
        identity_identifier_values
    )
    if (
        not provider_name
        or profile.provider.strip().lower() != provider_name
        or (profile.canonical_symbol or "").strip().upper() != symbol
        or not profile_domain_key
        or not profile.listings
    ):
        profile_outcome.status = "no_match"
        profile_outcome.reason_code = "stable_identity_or_listing_authority_missing"
        outcomes.append(profile_outcome)
        return InstrumentAcquireResponse(
            request_id=body.request_id,
            status="identity_conflict",
            reason_code=profile_outcome.reason_code,
            source_outcomes=outcomes,
        )
    if existing is not None and existing.domain_key and existing.domain_key != profile_domain_key:
        profile_outcome.status = "failed"
        profile_outcome.reason_code = "existing_placeholder_identity_conflict"
        outcomes.append(profile_outcome)
        return InstrumentAcquireResponse(
            request_id=body.request_id,
            status="identity_conflict",
            reason_code=profile_outcome.reason_code,
            source_outcomes=outcomes,
        )
    retained_identifier_fallback = (
        existing is not None
        and not choose_domain_key(profile_identifier_values)
        and bool(retained_identifier_values)
    )
    if retained_identifier_fallback and existing is not None:
        existing_primary_type = existing.primary_identifier_type
        existing_primary_key = (
            make_domain_key(existing_primary_type, existing.primary_identifier_value)
            if existing_primary_type and existing.primary_identifier_value
            else None
        )
        if existing_primary_key is not None and existing_primary_key != profile_domain_key:
            profile_outcome.status = "failed"
            profile_outcome.reason_code = "existing_placeholder_identity_conflict"
            outcomes.append(profile_outcome)
            return InstrumentAcquireResponse(
                request_id=body.request_id,
                status="identity_conflict",
                reason_code=profile_outcome.reason_code,
                source_outcomes=outcomes,
            )
    if retained_identifier_fallback:
        domain_owner = (
            await db.execute(
                select(Instrument.id).where(
                    Instrument.domain_key == profile_domain_key,
                    Instrument.id != existing.id,
                )
            )
        ).scalar_one_or_none()
        if domain_owner is not None:
            profile_outcome.status = "failed"
            profile_outcome.reason_code = "provider_identity_maps_to_other_canonical_instrument"
            outcomes.append(profile_outcome)
            return InstrumentAcquireResponse(
                request_id=body.request_id,
                status="identity_conflict",
                reason_code=profile_outcome.reason_code,
                source_outcomes=outcomes,
            )
    canonical = await _find_existing_instrument_for_profile(db, profile)
    if existing is not None and canonical is not None and existing.id != canonical.id:
        profile_outcome.status = "failed"
        profile_outcome.reason_code = "provider_identity_maps_to_other_canonical_instrument"
        outcomes.append(profile_outcome)
        return InstrumentAcquireResponse(
            request_id=body.request_id,
            status="identity_conflict",
            reason_code=profile_outcome.reason_code,
            source_outcomes=outcomes,
        )
    try:
        canonical = await ingest_provider_profile(
            db, profile, instrument=canonical or existing, allow_external_identifier=False
        )
        # This exact provider profile was fetched only after the selected
        # provider/symbol matched and its stable external identifier plus
        # listing authority were validated above.  The ingestion flag prevents
        # fallback identifier discovery; apply only the profile's explicit
        # identifiers here so a valid scaffold can be resolved without
        # weakening collision quarantine or trusting inferred identifiers.
        await apply_domain_identity(
            db,
            canonical,
            identifiers=identity_identifier_values,
            provider_name=provider_name,
            provider_symbol=provider_symbol,
            exchange_mic=normalize_exchange_mic(profile.exchange),
            candidate_payload=build_profile_snapshot_payload(profile),
        )
        if retained_identifier_fallback:
            selected_identifier = next(
                (
                    (identifier_type, value)
                    for identifier_type, value in retained_identifier_values.items()
                    if make_domain_key(identifier_type, value) == profile_domain_key
                ),
                None,
            )
            if selected_identifier is not None and (
                not canonical.primary_identifier_value
                or canonical.primary_identifier_type
                in {InstrumentIdentifierType.INTERNAL.value, InstrumentIdentifierType.CIK.value}
            ):
                identifier_type, identifier_value = selected_identifier
                primary_identifiers = (
                    (
                        await db.execute(
                            select(InstrumentIdentifier).where(
                                InstrumentIdentifier.instrument_id == canonical.id,
                                InstrumentIdentifier.is_active.is_(True),
                                InstrumentIdentifier.is_primary.is_(True),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                for primary_identifier in primary_identifiers:
                    primary_identifier.is_primary = False
                canonical.primary_identifier_type = identifier_type
                canonical.primary_identifier_value = identifier_value
                persisted_identifier = (
                    await db.execute(
                        select(InstrumentIdentifier).where(
                            InstrumentIdentifier.instrument_id == canonical.id,
                            InstrumentIdentifier.identifier_type
                            == InstrumentIdentifierType(identifier_type),
                            InstrumentIdentifier.identifier_value == identifier_value,
                            InstrumentIdentifier.is_active.is_(True),
                        )
                    )
                ).scalar_one_or_none()
                if persisted_identifier is not None:
                    persisted_identifier.is_primary = True
        await db.commit()
    except IntegrityError:
        await db.rollback()
        profile_outcome.status = "failed"
        profile_outcome.reason_code = "canonical_identity_conflict"
        outcomes.append(profile_outcome)
        return InstrumentAcquireResponse(
            request_id=body.request_id,
            status="identity_conflict",
            reason_code=profile_outcome.reason_code,
            source_outcomes=outcomes,
        )
    canonical = await _reload_instrument_full(canonical.id, db)
    identity = await _qualified_identity(
        db,
        canonical,
        provider_name,
        provider_symbol,
        str(exact_exchange_code or "").strip() or None,
    )
    if identity is None or canonical.symbol.strip().upper() != symbol:
        profile_outcome.status = "failed"
        profile_outcome.reason_code = "canonical_identity_not_fully_qualified"
        outcomes.append(profile_outcome)
        return InstrumentAcquireResponse(
            request_id=body.request_id,
            status="identity_conflict",
            reason_code=profile_outcome.reason_code,
            source_outcomes=outcomes,
        )
    profile_outcome.status = "returned"
    profile_outcome.result_count = 1
    outcomes.append(profile_outcome)
    return InstrumentAcquireResponse(
        request_id=body.request_id,
        status="resolved",
        instrument=identity,
        source_outcomes=outcomes,
    )


@router.get(
    "/{instrument_id}/history-availability",
    response_model=HistoryAvailabilityResponse,
)
async def get_instrument_history_availability(
    instrument_id: int,
    timeframe: Timeframe = Query(default=Timeframe.D1),
    adjusted: bool = Query(default=True),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_user),
):
    """Read current reviewed history bounds without reserving quota or transport."""
    instrument = (
        await db.execute(
            select(Instrument).where(
                Instrument.id == instrument_id,
                Instrument.is_synthetic.is_(False),
            )
        )
    ).scalar_one_or_none()
    if instrument is None:
        raise HTTPException(404, detail={"code": "canonical_instrument_not_found"})

    max_bars = max(1, int(settings.PROVIDER_ON_DEMAND_MAX_REQUESTED_BARS))
    base = {
        "instrument_id": instrument.id,
        "symbol": instrument.symbol,
        "timeframe": timeframe,
        "adjusted": adjusted,
        "max_requested_bars": max_bars,
    }
    if await _qualified_identity(db, instrument) is None:
        return HistoryAvailabilityResponse(
            **base,
            status="held",
            reason_code="canonical_identity_unresolved",
        )

    with bind_explicit_provider_acquisition(
        request_id=f"history-availability:{instrument.id}:{uuid4()}",
        operations=frozenset({(ProviderCapability.PRICE_HISTORY, "fetch_ohlcv")}),
        instrument_id=instrument.id,
        symbol=instrument.symbol,
    ):
        now = datetime.now(UTC)
        request_window_start = now - timedelta(
            seconds=TIMEFRAME_SECONDS[timeframe] * max(0, max_bars - 1)
        )
        chain = await resolve_provider_chain(
            db,
            ProviderCapability.PRICE_HISTORY,
            instrument_id=instrument.id,
            provider_symbol=instrument.symbol,
            operation=f"fetch_ohlcv:{timeframe.value}",
            operation_cost_overrides=ohlcv_operation_cost_overrides(
                timeframe, request_window_start, now
            ),
            adjusted=adjusted,
            read_only=True,
        )
    admitted_bounds: list[datetime] = []
    bound_failures: list[str] = []
    for resolved in chain:
        quota_policy = resolved.entitlement.quota_policy
        constraints = (
            quota_policy.get("history_constraints") if isinstance(quota_policy, dict) else None
        )
        if not isinstance(constraints, dict):
            bound_failures.append("history_depth_unknown")
            continue
        earliest, reason = provider_history_bound_start(constraints, now=now)
        if earliest is None:
            bound_failures.append(reason or "history_depth_invalid")
            continue
        admitted_bounds.append(earliest)

    if admitted_bounds:
        return HistoryAvailabilityResponse(
            **base,
            status="eligible",
            earliest_start=min(admitted_bounds),
        )
    reason_code = (
        "no_eligible_history_provider"
        if not chain
        else "history_depth_unknown"
        if "history_depth_unknown" in bound_failures
        else "history_depth_invalid"
    )
    if reason_code == "no_eligible_history_provider":
        # No provider can supply history, but canonical local bars may already
        # cover the default window. Report that without calling any provider.
        # Same aligned default chunk the worker would have requested, so local
        # bars that cover the worker's window also cover this check.
        from app.tasks.data_tasks import _history_chunk_start

        window_end = _history_chunk_start(now, timeframe, 1)
        window_start = _history_chunk_start(window_end, timeframe, max_bars)
        local_bars = await fetch_ohlcv(
            db,
            instrument,
            timeframe,
            window_start,
            end=window_end,
            adjusted=adjusted,
            allow_provider_fetch=False,
        )
        if local_bars:
            local_coverage = assess_ohlcv_coverage(
                local_bars,
                timeframe,
                window_start,
                window_end,
                calendar=_coverage_calendar(instrument),
            )
            if local_coverage.status.value == "ready" and local_coverage.covered_start:
                return HistoryAvailabilityResponse(
                    **base,
                    status="eligible",
                    earliest_start=local_coverage.covered_start,
                    reason_code="local_canonical_coverage",
                )
    return HistoryAvailabilityResponse(**base, status="held", reason_code=reason_code)


@router.post("/{instrument_id}/history-acquisitions", response_model=HistoryAcquisitionResponse)
async def acquire_instrument_history(
    instrument_id: int,
    body: HistoryAcquisitionRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Explicitly fill one selected canonical instrument/timeframe range."""

    del current_user
    instrument = (
        await db.execute(
            select(Instrument)
            .options(
                selectinload(Instrument.listings).selectinload(InstrumentListing.exchange),
                selectinload(Instrument.equity_detail),
            )
            .where(Instrument.id == instrument_id, Instrument.is_synthetic.is_(False))
        )
    ).scalar_one_or_none()
    if instrument is None:
        raise HTTPException(404, detail={"code": "canonical_instrument_not_found"})
    if await _qualified_identity(db, instrument) is None:
        raise HTTPException(409, detail={"code": "canonical_identity_unresolved"})
    start = body.start.astimezone(UTC)
    end = body.end.astimezone(UTC)
    operation = f"fetch_ohlcv:{body.timeframe.value}"
    max_bars = max(1, int(settings.PROVIDER_ON_DEMAND_MAX_REQUESTED_BARS))
    requested_intervals = math.ceil(
        (end - start).total_seconds() / TIMEFRAME_SECONDS[body.timeframe]
    )
    range_limit_exceeded = requested_intervals + 1 > max_bars
    # Inspect only the selected/default series before planning any provider
    # work. The same series predicate drives ordinary cache reads and keeps
    # alternate feeds from inflating coverage or hiding missing slices.
    cached = (
        []
        if range_limit_exceeded
        else list(
            (
                await db.execute(
                    select(OHLCVBar)
                    .where(
                        OHLCVBar.instrument_id == instrument.id,
                        OHLCVBar.timeframe == body.timeframe,
                        OHLCVBar.is_adjusted.is_(body.adjusted),
                        OHLCVBar.ts >= start,
                        OHLCVBar.ts <= end,
                        _default_series_bar_condition(instrument.id, body.timeframe, body.adjusted),
                    )
                    .order_by(OHLCVBar.ts)
                    .limit(max_bars + 1)
                )
            )
            .scalars()
            .all()
        )
    )
    limit_reason = (
        "application_requested_range_limit_exceeded"
        if range_limit_exceeded
        else _history_application_limit_reason(
            timeframe=body.timeframe,
            start=start,
            end=end,
            cached_bars=cached,
            calendar=_coverage_calendar(instrument),
        )
    )
    if limit_reason is not None:
        execution_status = "held"
        reason_code = limit_reason
        held_error: Exception | None = None
    else:
        held_error = None
        try:
            with bind_explicit_provider_acquisition(
                request_id=body.request_id,
                operations=frozenset({(ProviderCapability.PRICE_HISTORY, "fetch_ohlcv")}),
                instrument_id=instrument.id,
                symbol=instrument.symbol,
                provider_names=(
                    frozenset({body.source_provider}) if body.source_provider is not None else None
                ),
            ):
                await fetch_ohlcv(
                    db,
                    instrument,
                    body.timeframe,
                    start,
                    end,
                    body.adjusted,
                    allow_provider_fetch=True,
                )
            execution_status = "returned"
            reason_code = None
        except ProviderRequestScopeDeniedError as exc:
            execution_status = "held"
            reason_code = exc.reason_code
            held_error = exc
        except ProviderRateLimitError as exc:
            execution_status = "held"
            reason_code = "provider_capacity_unavailable"
            held_error = exc
        except ProviderQuotaAdmissionError as exc:
            execution_status = "held"
            reason_code = "provider_quota_admission_denied"
            held_error = exc
        except ProviderQuotaCoordinatorError as exc:
            execution_status = "held"
            reason_code = "provider_quota_coordinator_unavailable"
            held_error = exc
        except ProviderQuotaUnknownError as exc:
            execution_status = "held"
            reason_code = "provider_quota_contract_unknown"
            held_error = exc
        except ProviderNoDataError:
            execution_status = "no_data"
            reason_code = "no_admitted_provider_data"
        except Exception as exc:
            logger.error(
                "Unexpected history acquisition error request_id=%s instrument_id=%s error_type=%s",
                body.request_id,
                instrument.id,
                type(exc).__name__,
            )
            execution_status = "failed"
            reason_code = "history_acquisition_failed"

    persisted = list(
        (
            await db.execute(
                select(OHLCVBar)
                .where(
                    OHLCVBar.instrument_id == instrument.id,
                    OHLCVBar.timeframe == body.timeframe,
                    OHLCVBar.is_adjusted.is_(body.adjusted),
                    _default_series_bar_condition(instrument.id, body.timeframe, body.adjusted),
                    OHLCVBar.ts >= start,
                    OHLCVBar.ts <= end,
                )
                .order_by(OHLCVBar.ts)
                .limit(max_bars + 1)
            )
        )
        .scalars()
        .all()
    )
    coverage = assess_ohlcv_coverage(
        persisted,
        body.timeframe,
        start,
        end,
        calendar=_coverage_calendar(instrument),
    )
    outcomes: list[InstrumentAcquisitionSourceOutcome] = []
    source_ids = {bar.data_source_id for bar in persisted if bar.data_source_id is not None}
    if source_ids:
        sources = (
            (await db.execute(select(DataSource).where(DataSource.id.in_(source_ids))))
            .scalars()
            .all()
        )
        outcomes.extend(
            InstrumentAcquisitionSourceOutcome(
                provider=source.name,
                capability=ProviderCapability.PRICE_HISTORY.value,
                operation=operation,
                status="used",
                result_count=sum(1 for bar in persisted if bar.data_source_id == source.id),
            )
            for source in sources
        )
    if execution_status == "held" and not outcomes and not reason_code.startswith("application_"):
        outcomes = await _held_provider_outcomes(db, ProviderCapability.PRICE_HISTORY, operation)
    if execution_status == "held" and held_error is not None:
        held_provider = str(getattr(held_error, "provider_name", "") or "").strip().lower()
        held_outcome = next(
            (
                item
                for item in outcomes
                if item.capability == ProviderCapability.PRICE_HISTORY.value
                and item.operation == operation
                and (not held_provider or item.provider.strip().lower() == held_provider)
            ),
            None,
        )
        if held_outcome is None:
            outcomes.append(
                InstrumentAcquisitionSourceOutcome(
                    provider=held_provider or "provider_chain",
                    capability=ProviderCapability.PRICE_HISTORY.value,
                    operation=operation,
                    status="held",
                    reason_code=reason_code,
                    error_type=type(held_error).__name__,
                    retry_at=getattr(held_error, "retry_at", None),
                )
            )
        else:
            held_outcome.reason_code = reason_code
            held_outcome.error_type = type(held_error).__name__
            held_outcome.retry_at = getattr(held_error, "retry_at", None)
    response_limit_exceeded = len(persisted) > max_bars
    if reason_code in {
        "application_requested_range_limit_exceeded",
        "application_missing_slice_limit_exceeded",
    }:
        response_status = "held"
    elif response_limit_exceeded:
        response_status = "partial"
        reason_code = "application_response_bar_limit_exceeded"
    elif coverage.status.value == "ready":
        response_status = "complete"
    elif execution_status == "held":
        response_status = "held"
    elif coverage.bar_count:
        response_status = "partial"
    elif execution_status == "failed":
        response_status = "failed"
    else:
        response_status = "no_data"
    return HistoryAcquisitionResponse(
        request_id=body.request_id,
        status=response_status,
        reason_code=reason_code or coverage.explanation,
        instrument_id=instrument.id,
        symbol=instrument.symbol,
        timeframe=body.timeframe,
        adjusted=body.adjusted,
        requested_start=start,
        requested_end=end,
        coverage={
            "status": coverage.status.value,
            "covered_start": coverage.covered_start,
            "covered_end": coverage.covered_end,
            "bar_count": coverage.bar_count,
            "missing_slices": [
                HistoryCoverageSlice(start=left, end=right)
                for left, right in coverage.missing_slices
            ],
        },
        # Return only canonical rows that survived persistence/readback; the
        # fetch result itself is not proof that the database accepted them.
        bars=persisted[:max_bars],
        source_outcomes=outcomes,
    )


@router.get("/search", response_model=list[InstrumentSearchResult])
async def search_instruments(
    q: str = Query(..., min_length=1),
    types: str | None = Query(None),
    canonical_only: bool = Query(
        False,
        description="Search only local data; also forced when request-driven mode is enabled.",
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # In request-driven mode the legacy GET remains local-only even when older
    # callers omit canonical_only. Outside that mode retain its prior behavior.
    canonical_only = canonical_only or settings.PROVIDER_REQUEST_DRIVEN_ONLY
    if is_expression(q):
        return []

    allowed_types = _parse_search_type_filter(types)
    result = await db.execute(
        select(Instrument)
        .options(
            selectinload(Instrument.equity_detail),
            selectinload(Instrument.instrument_type),
            selectinload(Instrument.listings).selectinload(InstrumentListing.exchange),
        )
        .where(
            Instrument.is_synthetic.is_(False),
            or_(Instrument.symbol.ilike(f"%{q}%"), Instrument.name.ilike(f"%{q}%")),
        )
        .limit(25)
    )
    local = result.scalars().all()
    merged: dict[str, InstrumentSearchResult] = {}
    for item in [
        InstrumentSearchResult(
            symbol=i.symbol,
            name=i.name,
            exchange=_instrument_search_exchange(i),
            type=i.instrument_type.name if i.instrument_type else "",
            instrument_id=i.id,
            domain_key=i.domain_key,
            identity_status=i.identity_status,
        )
        for i in local
    ]:
        if not _matches_search_type_filter(item.type, allowed_types):
            continue
        merged[item.symbol] = item
    if not canonical_only:
        provider_results = await search_provider_instruments_async(db, q)
        for row in provider_results:
            symbol = row.get("symbol", "")
            if not symbol or symbol in merged:
                continue
            if not _matches_search_type_filter(row.get("type", ""), allowed_types):
                continue
            merged[symbol] = InstrumentSearchResult(
                symbol=symbol,
                name=row.get("name", ""),
                exchange=row.get("exchange", ""),
                type=row.get("type", ""),
            )
    ranked = sorted(
        merged.values(),
        key=lambda item: _search_result_priority(
            q,
            symbol=item.symbol,
            name=item.name,
            type_name=item.type,
        ),
    )
    return ranked[:10]


@router.get("/browse")
async def browse_instruments(
    q: str | None = Query(None),
    instrument_type: str | None = Query(None),
    sector: str | None = Query(None),
    industry: str | None = Query(None),
    market_cap_tier: str | None = Query(None),
    country: str | None = Query(None),
    currency: str | None = Query(None),
    exchange: str | None = Query(None),
    ids: str | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Browse/filter instruments by fundamental criteria with pagination.
    Returns instruments with basic info + equity_detail for sector/industry.
    """
    stmt = (
        select(Instrument)
        .options(
            selectinload(Instrument.equity_detail),
            selectinload(Instrument.instrument_type),
        )
        .where(Instrument.is_active.is_(True))
        .where(Instrument.is_synthetic.is_(False))
    )

    if ids:
        id_list = [int(i) for i in ids.split(",") if i.strip().isdigit()]
        if id_list:
            stmt = stmt.where(Instrument.id.in_(id_list))

    if q:
        stmt = stmt.where(or_(Instrument.symbol.ilike(f"%{q}%"), Instrument.name.ilike(f"%{q}%")))

    if instrument_type:
        stmt = stmt.join(Instrument.instrument_type).where(
            InstrumentType.name.ilike(f"%{instrument_type}%")
        )

    if currency:
        stmt = stmt.where(Instrument.currency == currency.upper())

    # EquityDetail filters — only join when needed
    needs_equity_join = any(
        f is not None for f in [sector, industry, market_cap_tier, country, exchange]
    )
    if needs_equity_join:
        stmt = stmt.join(EquityDetail, EquityDetail.instrument_id == Instrument.id, isouter=True)
        if sector:
            stmt = stmt.where(EquityDetail.sector.ilike(f"%{sector}%"))
        if industry:
            # industry filter implicitly covers its sector — no separate sector filter needed
            stmt = stmt.where(EquityDetail.industry.ilike(f"%{industry}%"))
        if market_cap_tier:
            stmt = stmt.where(EquityDetail.market_cap_tier == market_cap_tier)
        if country:
            stmt = stmt.where(EquityDetail.country.ilike(f"%{country}%"))
        if exchange:
            stmt = stmt.where(EquityDetail.exchange_mic.ilike(f"%{exchange}%"))

    # Count total for pagination metadata
    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = (await db.execute(count_stmt)).scalar_one()

    stmt = stmt.offset((page - 1) * page_size).limit(page_size)
    rows = (await db.execute(stmt)).scalars().all()

    items = []
    for inst in rows:
        eq = inst.equity_detail
        items.append(
            {
                "id": inst.id,
                "symbol": inst.symbol,
                "name": inst.name,
                "domain_key": inst.domain_key,
                "identity_status": inst.identity_status,
                "currency": inst.currency,
                "type": inst.instrument_type.name if inst.instrument_type else None,
                "sector": eq.sector if eq else None,
                "industry": eq.industry if eq else None,
                "market_cap_tier": eq.market_cap_tier if eq else None,
                "country": eq.country if eq else None,
                "exchange": eq.exchange_mic if eq else None,
            }
        )

    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": items,
    }


@router.get("/filter-options")
async def get_filter_options(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return distinct values for screener/browse dropdown filters."""
    from sqlalchemy import distinct

    sectors = (
        (
            await db.execute(
                select(distinct(EquityDetail.sector)).where(EquityDetail.sector.isnot(None))
            )
        )
        .scalars()
        .all()
    )
    industries = (
        (
            await db.execute(
                select(distinct(EquityDetail.industry)).where(EquityDetail.industry.isnot(None))
            )
        )
        .scalars()
        .all()
    )
    countries = (
        (
            await db.execute(
                select(distinct(EquityDetail.country)).where(EquityDetail.country.isnot(None))
            )
        )
        .scalars()
        .all()
    )
    exchanges = (
        (
            await db.execute(
                select(distinct(EquityDetail.exchange_mic)).where(
                    EquityDetail.exchange_mic.isnot(None)
                )
            )
        )
        .scalars()
        .all()
    )
    currencies = (
        (
            await db.execute(
                select(distinct(Instrument.currency)).where(Instrument.currency.isnot(None))
            )
        )
        .scalars()
        .all()
    )

    return {
        "sectors": sorted(sectors),
        "industries": sorted(industries),
        "countries": sorted(countries),
        "exchanges": sorted(exchanges),
        "currencies": sorted(currencies),
    }


class HeatmapRequest(BaseModel):
    instrument_ids: list[int]
    timeframe: Timeframe = Timeframe.D1
    sparkline_bars: int = Field(20, ge=2, le=120)
    include_sparklines: bool = True


class SeasonalityRecord(BaseModel):
    year: int
    month: int
    open: float
    high: float
    low: float
    close: float
    volume: float | None = None
    performance: float
    high_low_range: float
    volatility: float
    volume_change: float | None = None


class SeasonalityMonth(BaseModel):
    month: int
    label: str
    sample_count: int
    avg_performance: float | None
    median_performance: float | None
    win_rate: float | None
    best: float | None
    worst: float | None
    avg_high_low_range: float | None
    avg_volatility: float | None
    avg_volume_change: float | None
    records: list[SeasonalityRecord]


class SeasonalityResponse(BaseModel):
    symbol: str
    months: list[SeasonalityMonth]
    coverage_preflight: dict[str, object] = Field(default_factory=dict)


class ResolveExpressionBody(BaseModel):
    expression: str


class ResolveExpressionOut(BaseModel):
    symbol: str


class CanonicalSymbolResolutionBody(BaseModel):
    """Bounded symbol batch used by provider-neutral workstation surfaces."""

    symbols: list[str] = Field(min_length=1, max_length=500)


class CanonicalSymbolResolution(BaseModel):
    symbol: str
    instrument_id: int


class CanonicalSymbolResolutionOut(BaseModel):
    resolved: list[CanonicalSymbolResolution]
    missing: list[str]


@router.post("/resolve-canonical", response_model=CanonicalSymbolResolutionOut)
async def resolve_canonical_symbols(
    body: CanonicalSymbolResolutionBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Resolve a bounded symbol set against the local security master only.

    This endpoint deliberately has no provider fallback.  It is used when a user
    turns an arbitrary symbol selection into a locked, ephemeral WatchlistSource;
    callers can save that source as a personal watchlist when durable membership
    is required.
    """

    del current_user  # authentication is still required; no user-specific lookup is needed
    symbols: list[str] = []
    for raw in body.symbols:
        symbol = raw.strip().upper()
        if symbol and symbol not in symbols:
            symbols.append(symbol)
    if not symbols:
        raise HTTPException(status_code=422, detail={"code": "empty_symbol_batch"})

    result = await db.execute(
        select(Instrument.id, Instrument.symbol).where(
            Instrument.symbol.in_(symbols),
            Instrument.is_synthetic.is_(False),
        )
    )
    by_symbol = {str(symbol).upper(): int(instrument_id) for instrument_id, symbol in result.all()}
    return CanonicalSymbolResolutionOut(
        resolved=[
            CanonicalSymbolResolution(symbol=symbol, instrument_id=by_symbol[symbol])
            for symbol in symbols
            if symbol in by_symbol
        ],
        missing=[symbol for symbol in symbols if symbol not in by_symbol],
    )


@router.post("/resolve-expression", response_model=ResolveExpressionOut)
async def resolve_expression(
    body: ResolveExpressionBody,
    canonical_only: bool = Query(
        False,
        description="Resolve only local constituents; also forced in request-driven mode.",
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Create or retrieve a synthetic instrument from already-canonical local constituents
    (e.g. 'SPY/GLD', '(SPY*0.5)/QQQ').

    - Normalises the expression to a canonical upper-case form.
    - Verifies every constituent ticker already exists; missing constituents remain unavailable.
    - If a synthetic instrument with the same normalised expression already exists,
      returns the existing row.  Otherwise creates a new one.
    """
    try:
        canonical = normalize_expression(body.expression)
        tickers = extract_tickers(canonical)
    except ExpressionError as exc:
        raise HTTPException(400, str(exc))

    if len(tickers) < 2 and not any(c in canonical for c in ("+", "-", "*", "/")):
        raise HTTPException(400, "Input does not look like an arithmetic expression")

    canonical_only = canonical_only or settings.PROVIDER_REQUEST_DRIVEN_ONLY
    # Resolve every constituent locally first. Provider discovery remains
    # available to legacy callers only when request-driven mode is disabled.
    constituents: dict[str, Instrument] = {}
    for ticker in tickers:
        result = await db.execute(
            select(Instrument).where(
                Instrument.symbol == ticker, Instrument.is_synthetic.is_(False)
            )
        )
        inst = result.scalar_one_or_none()
        if inst is None and not canonical_only:
            inst = await _create_from_provider(ticker, db)
        if inst is None:
            message = f"Constituent instrument '{ticker}' is not in the canonical security master"
            raise HTTPException(404, message)
        constituents[ticker] = inst

    # Return existing synthetic if already stored
    existing = await db.execute(
        select(Instrument)
        .options(
            selectinload(Instrument.synthetic_constituents),
            selectinload(Instrument.equity_detail),
            selectinload(Instrument.stats),
            selectinload(Instrument.instrument_type),
        )
        .where(Instrument.expression == canonical, Instrument.is_synthetic.is_(True))
    )
    synth = existing.scalar_one_or_none()
    if synth is not None:
        return ResolveExpressionOut(symbol=synth.symbol)

    # Determine instrument type (reuse "Synthetic" type or create it)
    type_result = await db.execute(select(InstrumentType).where(InstrumentType.name == "Synthetic"))
    synth_type = type_result.scalar_one_or_none()
    if synth_type is None:
        ac_result = await db.execute(select(AssetClass).where(AssetClass.name == "Synthetic"))
        synth_ac = ac_result.scalar_one_or_none()
        if synth_ac is None:
            synth_ac = AssetClass(name="Synthetic")
            db.add(synth_ac)
            await db.flush()
        synth_type = InstrumentType(name="Synthetic", asset_class_id=synth_ac.id)
        db.add(synth_type)
        await db.flush()

    synth = Instrument(
        symbol=canonical,
        name=canonical,
        is_active=True,
        is_synthetic=True,
        expression=canonical,
        instrument_type_id=synth_type.id,
    )
    db.add(synth)
    await db.flush()

    for ticker, inst in constituents.items():
        db.add(
            SyntheticConstituent(
                synthetic_instrument_id=synth.id,
                constituent_instrument_id=inst.id,
                ticker_alias=ticker,
            )
        )

    await db.commit()
    return ResolveExpressionOut(symbol=synth.symbol)


@router.post("/heatmap-data")
async def get_heatmap_data(
    body: HeatmapRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Batch-compute heatmap metrics for a list of instrument IDs.
    Returns one row per instrument with daily performance, RSI, relative-volume,
    distance to 52w high/low, and a timeframe-aware sparkline.
    """
    from collections import defaultdict

    if not body.instrument_ids:
        return []

    instrument_ids = list(dict.fromkeys(body.instrument_ids))[:500]  # dedup, cap at 500

    # ── 1. Load instrument metadata ──────────────────────────────────────────
    instr_result = await db.execute(
        select(Instrument)
        .options(
            selectinload(Instrument.equity_detail),
            selectinload(Instrument.stats),
        )
        .where(Instrument.id.in_(instrument_ids))
    )
    instruments: dict[int, Instrument] = {i.id: i for i in instr_result.scalars().all()}

    # ── 2. Batch-fetch D1 bars for calendar-style metrics ──────────────────
    cutoff = datetime.now(UTC) - timedelta(days=400)
    bars_result = await db.execute(
        select(OHLCVBar)
        .where(
            OHLCVBar.instrument_id.in_(instrument_ids),
            OHLCVBar.timeframe == Timeframe.D1,
            OHLCVBar.ts >= cutoff,
            OHLCVBar.is_adjusted.is_(True),
        )
        .order_by(OHLCVBar.instrument_id, OHLCVBar.ts)
    )
    bars_by_id: dict[int, list[OHLCVBar]] = defaultdict(list)
    for bar in bars_result.scalars().all():
        bars_by_id[bar.instrument_id].append(bar)

    daily_preflight = await preflight_ohlcv(
        db,
        evaluator="instrument_heatmap_daily",
        instrument_ids=instrument_ids,
        timeframe=Timeframe.D1,
        date_from=None,
        date_to=None,
        adjusted=True,
        cached_bars=bars_by_id,
        minimum_bars=252,
    )

    # ── 2b. Read selected-timeframe bars from the local cache only.
    # Broad evaluators must not fan out to providers while rendering a request.
    # Missing sparkline history remains explicit in the per-row preflight report
    # and is repaired by the normal refresh queue/worker path.
    sparkline_bars_by_id: dict[int, list[OHLCVBar]] = defaultdict(list)
    raw_sparkline_bars_by_id: dict[int, list[OHLCVBar]] = defaultdict(list)
    if body.include_sparklines:
        if body.timeframe == Timeframe.D1:
            raw_sparkline_bars_by_id.update(bars_by_id)
        else:
            sparkline_ranked = (
                select(
                    OHLCVBar.id.label("bar_id"),
                    func.row_number()
                    .over(
                        partition_by=OHLCVBar.instrument_id,
                        order_by=OHLCVBar.ts.desc(),
                    )
                    .label("row_number"),
                )
                .where(
                    OHLCVBar.instrument_id.in_(instrument_ids),
                    OHLCVBar.timeframe == body.timeframe,
                    OHLCVBar.is_adjusted.is_(True),
                )
                .subquery()
            )
            sparkline_result = await db.execute(
                select(OHLCVBar)
                .join(sparkline_ranked, OHLCVBar.id == sparkline_ranked.c.bar_id)
                .where(sparkline_ranked.c.row_number <= body.sparkline_bars)
                .order_by(OHLCVBar.instrument_id, OHLCVBar.ts)
            )
            for bar in sparkline_result.scalars().all():
                raw_sparkline_bars_by_id[bar.instrument_id].append(bar)
        for instr_id in instrument_ids:
            sparkline_bars_by_id[instr_id] = raw_sparkline_bars_by_id.get(instr_id, [])[
                -body.sparkline_bars :
            ]

    sparkline_preflight = (
        await preflight_ohlcv(
            db,
            evaluator="instrument_heatmap_sparkline",
            instrument_ids=instrument_ids,
            timeframe=body.timeframe,
            date_from=None,
            date_to=None,
            adjusted=True,
            cached_bars=raw_sparkline_bars_by_id,
            minimum_bars=1,
        )
        if body.include_sparklines
        else None
    )
    daily_items = {item.instrument_id: item.to_dict() for item in daily_preflight.items}
    sparkline_items = (
        {item.instrument_id: item.to_dict() for item in sparkline_preflight.items}
        if sparkline_preflight is not None
        else {}
    )

    # ── 3. Compute metrics per instrument ─────────────────────────────────────
    today_utc = datetime.now(UTC).date()
    month_start = today_utc.replace(day=1)
    year_start = today_utc.replace(month=1, day=1)

    def _pct(base: float | None, end: float | None) -> float | None:
        if base and end and base > 0:
            return (end - base) / base
        return None

    def _find_base_before(bars: list[OHLCVBar], cutoff_date) -> float | None:
        """Return the close of the last bar whose date is strictly before cutoff_date."""
        for bar in reversed(bars):
            bar_date = bar.ts.date() if hasattr(bar.ts, "date") else bar.ts
            if bar_date < cutoff_date:
                return float(bar.close)
        return None

    def _sparkline_for(instr_id: int) -> list[float]:
        """Return raw selected-timeframe closes; the client scales per tile."""
        spark_bars = sparkline_bars_by_id.get(instr_id, [])
        spark_closes = [float(b.close) for b in spark_bars]
        spark_raw = spark_closes[-body.sparkline_bars :]
        return [round(v, 6) for v in spark_raw]

    rows = []
    for instr_id in instrument_ids:
        inst = instruments.get(instr_id)
        if inst is None:
            continue

        bars = bars_by_id.get(instr_id, [])
        eq = inst.equity_detail
        stats = inst.stats
        n = len(bars)
        coverage_preflight = {
            "daily": daily_items.get(instr_id),
            "sparkline": sparkline_items.get(instr_id) if body.include_sparklines else None,
        }

        # Base metadata
        market_cap = float(stats.market_cap) if stats and stats.market_cap else None
        avg_vol_30d = float(stats.avg_volume_30d) if stats and stats.avg_volume_30d else None
        week52_high = float(stats.week52_high) if stats and stats.week52_high else None
        week52_low = float(stats.week52_low) if stats and stats.week52_low else None

        if not bars or instr_id not in daily_preflight.ready_instrument_ids:
            rows.append(
                {
                    "instrument_id": instr_id,
                    "symbol": inst.symbol,
                    "name": inst.name or inst.symbol,
                    "sector": eq.sector if eq else None,
                    "industry": eq.industry if eq else None,
                    "market_cap": market_cap,
                    "avg_volume_30d": avg_vol_30d,
                    "current_price": None,
                    "perf_1d": None,
                    "perf_1w": None,
                    "perf_1m": None,
                    "perf_mtd": None,
                    "perf_ytd": None,
                    "perf_1y": None,
                    "rsi_14": None,
                    "rel_volume": None,
                    "dist_52w_high": None,
                    "dist_52w_low": None,
                    "sparkline": _sparkline_for(instr_id),
                    "coverage_preflight": coverage_preflight,
                }
            )
            continue

        closes = [float(b.close) for b in bars]
        volumes = [float(b.volume) if b.volume is not None else 0.0 for b in bars]
        current_price = closes[-1]

        # Performance
        perf_1d = _pct(closes[-2], closes[-1]) if n >= 2 else None
        perf_1w = _pct(closes[-6], closes[-1]) if n >= 6 else None
        perf_1m = _pct(closes[-22], closes[-1]) if n >= 22 else None
        perf_1y = _pct(closes[-252], closes[-1]) if n >= 252 else None
        perf_mtd = _pct(_find_base_before(bars, month_start), current_price)
        perf_ytd = _pct(_find_base_before(bars, year_start), current_price)

        # RSI-14 (Wilder smoothing) — need at least 15 price changes
        rsi_14: float | None = None
        if n >= 15:
            changes = [closes[i] - closes[i - 1] for i in range(1, n)]
            gains = [max(c, 0.0) for c in changes]
            losses = [max(-c, 0.0) for c in changes]
            avg_gain = sum(gains[:14]) / 14.0
            avg_loss = sum(losses[:14]) / 14.0
            for i in range(14, len(changes)):
                avg_gain = (avg_gain * 13.0 + gains[i]) / 14.0
                avg_loss = (avg_loss * 13.0 + losses[i]) / 14.0
            if avg_loss == 0.0:
                rsi_14 = 100.0
            else:
                rsi_14 = round(100.0 - 100.0 / (1.0 + avg_gain / avg_loss), 2)

        # Relative volume (today's volume vs 30-day avg)
        rel_volume: float | None = None
        if avg_vol_30d and avg_vol_30d > 0 and volumes:
            rel_volume = round(volumes[-1] / avg_vol_30d, 3)

        # Distance to 52-week high / low
        dist_52w_high: float | None = None
        dist_52w_low: float | None = None
        if week52_high and week52_high > 0:
            dist_52w_high = round((current_price - week52_high) / week52_high, 4)
        if week52_low and week52_low > 0:
            dist_52w_low = round((current_price - week52_low) / week52_low, 4)

        rows.append(
            {
                "instrument_id": instr_id,
                "symbol": inst.symbol,
                "name": inst.name or inst.symbol,
                "sector": eq.sector if eq else None,
                "industry": eq.industry if eq else None,
                "market_cap": market_cap,
                "avg_volume_30d": avg_vol_30d,
                "current_price": current_price,
                "perf_1d": perf_1d,
                "perf_1w": perf_1w,
                "perf_1m": perf_1m,
                "perf_mtd": perf_mtd,
                "perf_ytd": perf_ytd,
                "perf_1y": perf_1y,
                "rsi_14": rsi_14,
                "rel_volume": rel_volume,
                "dist_52w_high": dist_52w_high,
                "dist_52w_low": dist_52w_low,
                "sparkline": _sparkline_for(instr_id),
                "coverage_preflight": coverage_preflight,
            }
        )

    return rows


MONTH_LABELS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


def _avg(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


@router.get("/{symbol:path}/seasonality/monthly", response_model=SeasonalityResponse)
async def get_monthly_seasonality(
    symbol: str,
    limit: int = Query(480, ge=24, le=1200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Instrument).where(Instrument.symbol == symbol.upper()))
    instrument = result.scalar_one_or_none()
    if instrument is None:
        raise HTTPException(404, f"Instrument '{symbol}' not found")
    await db.refresh(instrument, ["listings"])

    # Seasonality is an evaluator, so it must never turn a user request into
    # a provider fan-out.  A refresh worker can populate the canonical monthly
    # series; this request only evaluates what is already local and reports
    # whether the requested sample is complete.
    bars = await fetch_ohlcv_latest(
        db,
        instrument,
        Timeframe.MN,
        limit,
        True,
        allow_provider_fetch=False,
    )
    coverage_preflight = await preflight_ohlcv(
        db,
        evaluator="instrument_seasonality",
        instrument_ids=[instrument.id],
        timeframe=Timeframe.MN,
        date_from=None,
        date_to=None,
        mode="historical",
        adjusted=True,
        cached_bars={instrument.id: bars},
        minimum_bars=limit,
    )
    records_by_month: dict[int, list[SeasonalityRecord]] = {m: [] for m in range(1, 13)}

    previous_volume: float | None = None
    for bar in bars:
        open_ = float(bar.open)
        high = float(bar.high)
        low = float(bar.low)
        close = float(bar.close)
        volume = float(bar.volume) if bar.volume is not None else None
        if open_ <= 0:
            previous_volume = volume
            continue
        performance = (close - open_) / open_
        high_low_range = (high - low) / open_ if open_ else 0.0
        volatility = abs(math.log(close / open_)) if close > 0 else abs(performance)
        volume_change = (
            (volume - previous_volume) / previous_volume
            if volume is not None and previous_volume not in (None, 0)
            else None
        )
        month = bar.ts.month
        records_by_month[month].append(
            SeasonalityRecord(
                year=bar.ts.year,
                month=month,
                open=open_,
                high=high,
                low=low,
                close=close,
                volume=volume,
                performance=performance,
                high_low_range=high_low_range,
                volatility=volatility,
                volume_change=volume_change,
            )
        )
        previous_volume = volume

    months: list[SeasonalityMonth] = []
    for month in range(1, 13):
        records = sorted(records_by_month[month], key=lambda r: r.year, reverse=True)
        performances = [r.performance for r in records]
        ranges = [r.high_low_range for r in records]
        vols = [r.volatility for r in records]
        volume_changes = [r.volume_change for r in records if r.volume_change is not None]
        months.append(
            SeasonalityMonth(
                month=month,
                label=MONTH_LABELS[month - 1],
                sample_count=len(records),
                avg_performance=_avg(performances),
                median_performance=_median(performances),
                win_rate=_avg([1.0 if v > 0 else 0.0 for v in performances]),
                best=max(performances) if performances else None,
                worst=min(performances) if performances else None,
                avg_high_low_range=_avg(ranges),
                avg_volatility=_avg(vols),
                avg_volume_change=_avg(volume_changes),
                records=records,
            )
        )

    return SeasonalityResponse(
        symbol=instrument.symbol,
        months=months,
        coverage_preflight=coverage_preflight.to_dict(),
    )


@router.get("/{instrument_id}/membership", response_model=InstrumentMembership)
async def get_instrument_membership(
    instrument_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return which of the current user's watchlists and screeners contain this instrument."""
    # Watchlists
    wl_rows = (
        (
            await db.execute(
                select(Watchlist)
                .join(WatchlistItem, WatchlistItem.watchlist_id == Watchlist.id)
                .where(
                    Watchlist.user_id == current_user.id,
                    WatchlistItem.instrument_id == instrument_id,
                    WatchlistItem.left_screener_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )

    watchlists = [{"id": wl.id, "name": wl.name, "is_managed": wl.is_managed} for wl in wl_rows]

    # Screeners: membership means the latest result's matched_ids contains this instrument_id
    screener_rows = (
        (
            await db.execute(
                select(ScreenerDefinition).where(ScreenerDefinition.user_id == current_user.id)
            )
        )
        .scalars()
        .all()
    )

    screeners = []
    for sd in screener_rows:
        latest_result = (
            await db.execute(
                select(ScreenerResult)
                .where(ScreenerResult.screener_id == sd.id)
                .order_by(ScreenerResult.run_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

        in_current = latest_result is not None and instrument_id in (
            latest_result.matched_ids or []
        )
        screeners.append(
            {
                "id": sd.id,
                "name": sd.name,
                "last_run_at": latest_result.run_at.isoformat() if latest_result else None,
                "in_current_results": in_current,
            }
        )

    return InstrumentMembership(watchlists=watchlists, screeners=screeners)


MAX_SESSIONS_RANGE_DAYS = 120


@router.get("/{instrument_id}/sessions", response_model=InstrumentSessionsOut)
async def get_instrument_sessions(
    instrument_id: int,
    start: datetime = Query(...),
    end: datetime = Query(...),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_user),
):
    """Exchange session windows (overnight/pre/regular/post) overlapping a range.

    US cash equities return their venue windows in America/New_York; 24/7
    instruments (crypto) and FX return no sessions and a null calendar.
    """
    start = start if start.tzinfo is not None else start.replace(tzinfo=UTC)
    end = end if end.tzinfo is not None else end.replace(tzinfo=UTC)
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    if end < start:
        raise HTTPException(
            422, detail={"code": "invalid_sessions_range", "message": "end must not precede start"}
        )
    if end - start > timedelta(days=MAX_SESSIONS_RANGE_DAYS):
        raise HTTPException(
            422,
            detail={
                "code": "sessions_range_too_large",
                "message": f"range is capped at {MAX_SESSIONS_RANGE_DAYS} days",
            },
        )
    instrument = await db.get(Instrument, instrument_id)
    if instrument is None:
        raise HTTPException(404, detail={"code": "instrument_not_found"})

    primary_mics = {
        normalize_exchange_mic(getattr(listing.exchange, "mic", None))
        for listing in instrument.listings or []
        if listing.is_primary and listing.is_active and listing.exchange is not None
    }
    primary_mics.discard(None)
    if primary_mics and primary_mics <= EXTENDED_HOURS_MICS:
        mics: set[str] = set(primary_mics)
    elif not primary_mics and await instrument_coverage_calendar(db, instrument) == "XNYS":
        mics = {"XNYS"}  # no venue evidence: US equity-like USD instrument
    else:
        return InstrumentSessionsOut()
    windows = session_windows_between(mics, start, end)
    return InstrumentSessionsOut(
        timezone="America/New_York",
        calendar="XNYS",
        sessions=[
            InstrumentSessionWindowOut(
                trade_date=window.trade_date,
                session_code=window.session_code,
                opens_at=wire_datetime(window.opens_at) or "",
                closes_at=wire_datetime(window.closes_at) or "",
            )
            for window in windows
        ],
    )


@router.get("/{symbol:path}/data-coverage")
async def get_data_coverage(
    symbol: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Instrument).where(Instrument.symbol == symbol.upper()))
    instrument = result.scalar_one_or_none()
    if instrument is None:
        raise HTTPException(404, f"Instrument '{symbol}' not found")

    rows = (
        await db.execute(
            select(
                OHLCVBar.timeframe,
                func.min(OHLCVBar.ts).label("oldest"),
                func.max(OHLCVBar.ts).label("newest"),
                func.count().label("bar_count"),
            )
            .where(OHLCVBar.instrument_id == instrument.id, OHLCVBar.is_adjusted.is_(True))
            .group_by(OHLCVBar.timeframe)
        )
    ).all()

    coverage = {
        row.timeframe.value: {
            "oldest": row.oldest.isoformat() if row.oldest else None,
            "newest": row.newest.isoformat() if row.newest else None,
            "bar_count": row.bar_count,
        }
        for row in rows
    }

    instrument_id = instrument.id
    # End the read transaction before Redis I/O, so no database transaction is
    # held open while the progress hint is fetched.
    await db.commit()
    progress: dict | None = None
    try:
        redis = await get_shared_arq_pool()
        progress = await asyncio.wait_for(
            get_fetch_progress(instrument_id, redis), timeout=SHARED_POOL_CONNECT_TIMEOUT_SECONDS
        )
    except Exception:
        pass

    return {
        "instrument_id": instrument_id,
        "symbol": symbol.upper(),
        "coverage": coverage,
        "is_fetching": progress is not None and progress.get("status") == "in_progress",
        "fetch_progress": progress,
    }


@router.get("/{symbol:path}/provenance")
async def get_instrument_provenance(
    symbol: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(Instrument)
        .options(
            selectinload(Instrument.equity_detail),
            selectinload(Instrument.stats),
            selectinload(Instrument.option_detail),
            selectinload(Instrument.identifiers),
            selectinload(Instrument.listings).selectinload(InstrumentListing.exchange),
        )
        .where(Instrument.symbol == symbol.upper())
    )
    instrument = result.scalar_one_or_none()
    if instrument is None:
        raise HTTPException(404, f"Instrument '{symbol}' not found")

    snapshots = (
        (
            await db.execute(
                select(InstrumentProfileSnapshot)
                .where(InstrumentProfileSnapshot.instrument_id == instrument.id)
                .order_by(InstrumentProfileSnapshot.observed_at.desc())
                .limit(10)
            )
        )
        .scalars()
        .all()
    )
    dataset_states = (
        (
            await db.execute(
                select(InstrumentDatasetState)
                .where(InstrumentDatasetState.instrument_id == instrument.id)
                .order_by(InstrumentDatasetState.updated_at.desc())
            )
        )
        .scalars()
        .all()
    )
    identifier_snapshots = (
        (
            await db.execute(
                select(InstrumentIdentifierSnapshot)
                .where(InstrumentIdentifierSnapshot.instrument_id == instrument.id)
                .order_by(InstrumentIdentifierSnapshot.observed_at.desc())
                .limit(10)
            )
        )
        .scalars()
        .all()
    )
    latest_price_snapshots = (
        (
            await db.execute(
                select(LatestPriceSnapshot)
                .where(LatestPriceSnapshot.instrument_id == instrument.id)
                .order_by(LatestPriceSnapshot.observed_at.desc())
                .limit(10)
            )
        )
        .scalars()
        .all()
    )

    return {
        "instrument_id": instrument.id,
        "symbol": instrument.symbol,
        "field_provenance": instrument.field_provenance or {},
        "equity_detail": instrument.equity_detail.field_provenance
        if instrument.equity_detail
        else {},
        "stats": instrument.stats.field_provenance if instrument.stats else {},
        "option_detail": instrument.option_detail.field_provenance
        if instrument.option_detail
        else {},
        "identifiers": [
            {
                "identifier_type": row.identifier_type.value,
                "identifier_value": row.identifier_value,
                "is_primary": row.is_primary,
                "is_active": row.is_active,
                "data_source_id": row.data_source_id,
                "extra_data": row.extra_data,
            }
            for row in instrument.identifiers
        ],
        "listings": [
            {
                "ticker": row.ticker,
                "currency": row.currency,
                "is_primary": row.is_primary,
                "is_active": row.is_active,
                "effective_at": row.effective_at,
                "known_at": row.known_at,
                "delisted_at": row.delisted_at,
                "exchange": (
                    {
                        "id": row.exchange.id,
                        "mic": row.exchange.mic,
                        "name": row.exchange.name,
                        "country_code": row.exchange.country_code,
                        "timezone": row.exchange.timezone,
                        "market_open": row.exchange.market_open,
                        "market_close": row.exchange.market_close,
                        "currency": row.exchange.currency,
                    }
                    if row.exchange
                    else None
                ),
            }
            for row in instrument.listings
        ],
        "profile_snapshots": [
            {
                "provider_symbol": row.provider_symbol,
                "observed_at": row.observed_at,
                "fetched_at": row.fetched_at,
                "profile_hash": row.profile_hash,
                "payload": row.payload,
            }
            for row in snapshots
        ],
        "identifier_snapshots": [
            {
                "provider_symbol": row.provider_symbol,
                "observed_at": row.observed_at,
                "fetched_at": row.fetched_at,
                "snapshot_hash": row.snapshot_hash,
                "payload": row.payload,
            }
            for row in identifier_snapshots
        ],
        "latest_price_snapshots": [
            {
                "provider_symbol": row.provider_symbol,
                "observed_at": row.observed_at,
                "fetched_at": row.fetched_at,
                "price": float(row.price),
                "payload": row.payload,
            }
            for row in latest_price_snapshots
        ],
        "dataset_states": [
            {
                "dataset_type": row.dataset_type,
                "dataset_key": row.dataset_key,
                "status": row.status.value,
                "coverage_start": row.coverage_start,
                "coverage_end": row.coverage_end,
                "observed_at": row.observed_at,
                "fetched_at": row.fetched_at,
                "stale_after": row.stale_after,
                "extra_data": row.extra_data,
            }
            for row in dataset_states
        ],
    }


@router.get("/{symbol:path}", response_model=InstrumentOut)
async def get_instrument(
    symbol: str,
    background_tasks: BackgroundTasks,
    canonical_only: bool = Query(
        False,
        description="Resolve locally; provider discovery is disabled in request-driven mode.",
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    canonical_only = canonical_only or settings.PROVIDER_REQUEST_DRIVEN_ONLY
    result = await db.execute(
        select(Instrument)
        .options(
            selectinload(Instrument.equity_detail),
            selectinload(Instrument.instrument_type),
            selectinload(Instrument.stats),
            selectinload(Instrument.identifiers),
            selectinload(Instrument.listings).selectinload(InstrumentListing.exchange),
            selectinload(Instrument.option_detail),
            selectinload(Instrument.synthetic_constituents),
        )
        .where(Instrument.symbol == symbol.upper())
    )
    instrument = result.scalar_one_or_none()

    if instrument is None and not canonical_only:
        instrument = await _create_from_provider(symbol.upper(), db)
        if instrument is None:
            raise HTTPException(404, f"Instrument '{symbol}' not found")
        background_tasks.add_task(_enqueue_bulk_fetch, instrument.id)
        background_tasks.add_task(_sync_instrument_events, instrument.id)
    elif instrument is None:
        raise HTTPException(404, f"Instrument '{symbol}' is not in the canonical security master")

    # Existing canonical instruments are a read-only local-database path. Provider
    # metadata enrichment belongs to scheduled/backfill jobs; doing it here would
    # make ordinary workstation symbol hydration fan out to SEC/market-data APIs,
    # introduce unpredictable latency, and violate the provider-neutral frontend
    # contract. Missing fields remain explicitly unavailable with their stored
    # provenance until a maintenance job refreshes them.
    if not instrument.is_synthetic and _needs_52w_stats_refresh(instrument):
        instrument = await _ensure_52w_stats(instrument, db)

    return instrument


async def _sync_instrument_events(instrument_id: int) -> None:
    try:
        async with AsyncSessionLocal() as session:
            instrument = await session.get(Instrument, instrument_id)
            if instrument is None:
                return
            await ensure_instrument_events_loaded(session, instrument)
            await session.commit()
    except Exception as exc:
        logger.warning("Background instrument event sync failed for %s: %s", instrument_id, exc)


async def _sync_instrument_identifier(instrument_id: int) -> None:
    try:
        async with AsyncSessionLocal() as session:
            instrument = await session.get(Instrument, instrument_id)
            if instrument is None:
                return
            await ensure_external_identifier(session, instrument)
            await session.commit()
    except Exception as exc:
        logger.warning("Background identifier sync failed for %s: %s", instrument_id, exc)


def _needs_metadata_refresh(instrument: Instrument) -> bool:
    stats = instrument.stats
    if stats and stats.computed_at:
        computed_at = stats.computed_at
        if computed_at.tzinfo is None:
            computed_at = computed_at.replace(tzinfo=UTC)
        if computed_at > datetime.now(UTC) - timedelta(days=7):
            return False
    return (
        instrument.currency is None
        or stats is None
        or stats.market_cap is None
        or stats.pe_ratio is None
        or stats.beta is None
        or stats.week52_high is None
        or stats.week52_low is None
    )


def _needs_52w_stats_refresh(instrument: Instrument) -> bool:
    stats = instrument.stats
    if stats is None or stats.week52_high is None or stats.week52_low is None:
        return True

    provenance = dict(stats.field_provenance or {})
    high_meta = provenance.get("week52_high") or {}
    low_meta = provenance.get("week52_low") or {}
    return (
        high_meta.get("source") != "internal_ohlcv_52w"
        or low_meta.get("source") != "internal_ohlcv_52w"
        or not high_meta.get("observed_at")
        or not low_meta.get("observed_at")
    )


async def _reload_instrument_full(instrument_id: int, db: AsyncSession) -> Instrument:
    """Re-query an instrument with all relationships needed by InstrumentOut eager-loaded."""
    result = await db.execute(
        select(Instrument)
        .options(
            selectinload(Instrument.equity_detail),
            selectinload(Instrument.instrument_type),
            selectinload(Instrument.stats),
            selectinload(Instrument.identifiers),
            selectinload(Instrument.listings).selectinload(InstrumentListing.exchange),
            selectinload(Instrument.option_detail),
            selectinload(Instrument.synthetic_constituents),
        )
        .where(Instrument.id == instrument_id)
    )
    return result.scalar_one()


async def _refresh_instrument_metadata(instrument: Instrument, db: AsyncSession) -> Instrument:
    """
    Fill missing metadata for existing instruments from the current market-data source.

    This is intentionally conservative: it only patches blank fields so user-visible
    catalogue data seeded earlier is not churned on every dashboard/widget load.
    """
    profile = await get_provider_profile_async(db, instrument.symbol, instrument_id=instrument.id)
    if profile is None:
        return instrument
    await db.flush()
    return await _reload_instrument_full(instrument.id, db)


async def _ensure_52w_stats(instrument: Instrument, db: AsyncSession) -> Instrument:
    """
    Compute 52-week high/low from D1 OHLCV bars (last 252 bars ≈ 1 trading year)
    using actual bar highs/lows and persist them synchronously so the first page load
    always has data.
    Other stats fields (market_cap, pe_ratio, etc.) remain None until a separate backfill.
    """
    import logging

    log = logging.getLogger(__name__)
    symbol = instrument.__dict__.get("symbol", "?")
    try:
        cutoff = datetime.now(UTC) - timedelta(days=366)
        high_row = (
            await db.execute(
                select(OHLCVBar.high.label("week52_high"), OHLCVBar.ts.label("week52_high_time"))
                .where(
                    OHLCVBar.instrument_id == instrument.id,
                    OHLCVBar.timeframe == "D1",
                    OHLCVBar.ts >= cutoff,
                    OHLCVBar.is_adjusted.is_(True),
                )
                .order_by(OHLCVBar.high.desc(), OHLCVBar.ts.asc())
                .limit(1)
            )
        ).one_or_none()
        low_row = (
            await db.execute(
                select(OHLCVBar.low.label("week52_low"), OHLCVBar.ts.label("week52_low_time"))
                .where(
                    OHLCVBar.instrument_id == instrument.id,
                    OHLCVBar.timeframe == "D1",
                    OHLCVBar.ts >= cutoff,
                    OHLCVBar.is_adjusted.is_(True),
                )
                .order_by(OHLCVBar.low.asc(), OHLCVBar.ts.asc())
                .limit(1)
            )
        ).one_or_none()

        if (
            high_row is None
            or high_row.week52_high is None
            or low_row is None
            or low_row.week52_low is None
        ):
            return instrument

        week52_high = float(high_row.week52_high)
        week52_low = float(low_row.week52_low)
        week52_high_time = high_row.week52_high_time
        week52_low_time = low_row.week52_low_time

        async with _52w_stats_lock(instrument.id):
            fetched_at = datetime.now(UTC).isoformat()
            stats = (
                await db.execute(
                    select(InstrumentStats).where(InstrumentStats.instrument_id == instrument.id)
                )
            ).scalar_one_or_none()
            if stats is None:
                stats = InstrumentStats(instrument_id=instrument.id)
                db.add(stats)
            stats.week52_high = week52_high
            stats.week52_low = week52_low
            field_provenance = dict(stats.field_provenance or {})
            field_provenance["week52_high"] = {
                "source": "internal_ohlcv_52w",
                "fetched_at": fetched_at,
                "observed_at": week52_high_time.date().isoformat() if week52_high_time else None,
                "provider_symbol": instrument.symbol,
            }
            field_provenance["week52_low"] = {
                "source": "internal_ohlcv_52w",
                "fetched_at": fetched_at,
                "observed_at": week52_low_time.date().isoformat() if week52_low_time else None,
                "provider_symbol": instrument.symbol,
            }
            stats.field_provenance = field_provenance
            await db.commit()
            log.info(
                "Computed 52w stats for %s: high=%.4f low=%.4f", symbol, week52_high, week52_low
            )
    except IntegrityError as exc:
        # A request handled by another worker may win the one-to-one insert
        # between our SELECT and COMMIT.  The winning row is authoritative;
        # recover it instead of turning linked-symbol hydration into HTTP 500.
        await db.rollback()
        existing = (
            await db.execute(
                select(InstrumentStats).where(InstrumentStats.instrument_id == instrument.id)
            )
        ).scalar_one_or_none()
        if existing is not None:
            log.info("Reused concurrently-created 52w stats for %s", symbol)
            return await _reload_instrument_full(instrument.id, db)
        log.warning("Failed to persist 52w stats for %s after integrity conflict: %s", symbol, exc)
        return instrument
    except Exception as exc:
        await db.rollback()
        log.warning("Failed to compute 52w stats for %s: %s", symbol, exc)
        return instrument

    return await _reload_instrument_full(instrument.id, db)


async def _enqueue_bulk_fetch(instrument_id: int):
    """Enqueue bulk historical fetch via ARQ when a new instrument is first seen."""
    try:
        from arq.connections import RedisSettings, create_pool

        from app.config import settings

        redis = await create_pool(RedisSettings.from_dsn(settings.REDIS_URL))
        await redis.enqueue_job("task_bulk_fetch_instrument", instrument_id)
        await redis.aclose()
    except Exception as e:
        import logging

        logging.getLogger(__name__).warning(f"Could not enqueue bulk fetch: {e}")


def _normalized_symbol_key(value: str | None) -> str:
    return (value or "").strip().upper()


def _is_ticker_shaped_query(value: str) -> bool:
    return re.fullmatch(r"[A-Z0-9][A-Z0-9./_-]{0,31}", _normalized_symbol_key(value)) is not None


def _discovery_profile_outcome(
    provider: str,
    status: str,
    reason_code: str | None = None,
    *,
    result_count: int | None = None,
    error_type: str | None = None,
    retry_at: datetime | None = None,
) -> dict:
    outcome = {
        "provider": provider,
        "capability": ProviderCapability.INSTRUMENT_METADATA.value,
        "operation": "get_instrument_profile",
        "status": status,
    }
    if reason_code is not None:
        outcome["reason_code"] = reason_code
    if result_count is not None:
        outcome["result_count"] = result_count
    if error_type is not None:
        outcome["error_type"] = error_type
    if retry_at is not None:
        outcome["retry_at"] = retry_at
    return outcome


def _discovery_profile_error(exc: Exception) -> tuple[str, str]:
    if isinstance(exc, ProviderRequestScopeDeniedError):
        return "held", exc.reason_code
    if isinstance(exc, ProviderRateLimitError):
        return "held", "provider_capacity_unavailable"
    if isinstance(exc, ProviderQuotaAdmissionError):
        return "held", "provider_quota_admission_denied"
    if isinstance(exc, ProviderQuotaCoordinatorError):
        return "held", "provider_quota_coordinator_unavailable"
    if isinstance(exc, ProviderQuotaUnknownError):
        return "held", "provider_quota_contract_unknown"
    if isinstance(exc, ProviderNoDataError):
        return "no_match", "exact_profile_not_found"
    return "failed", "exact_symbol_profile_lookup_failed"


def _provider_profile_lookup_error(exc: Exception) -> tuple[str, str]:
    """Keep expected profile admission holds distinct from lookup failures."""

    if isinstance(exc, ProviderRequestScopeDeniedError):
        return "held", exc.reason_code
    if isinstance(exc, ProviderRateLimitError):
        return "held", "provider_capacity_unavailable"
    if isinstance(exc, ProviderQuotaAdmissionError):
        return "held", "provider_quota_admission_denied"
    if isinstance(exc, ProviderQuotaCoordinatorError):
        return "held", "provider_quota_coordinator_unavailable"
    if isinstance(exc, ProviderQuotaUnknownError):
        return "held", "provider_quota_contract_unknown"
    if isinstance(exc, ProviderNoDataError):
        return "no_match", "exact_profile_not_found"
    if isinstance(exc, ProviderNotConfiguredError):
        return "failed", "provider_profile_source_not_configured"
    if isinstance(exc, ProviderResponseError):
        return "failed", "provider_profile_source_error"
    if _is_recoverable_provider_gap(exc):
        return "no_match", "provider_unavailable_for_operation"
    return "failed", "provider_profile_unavailable_or_mismatched"


def _is_expected_profile_source_failure(exc: Exception) -> bool:
    """Whether an exact metadata source may fail over without hiding code bugs."""

    return isinstance(
        exc,
        ProviderRequestScopeDeniedError
        | ProviderRateLimitError
        | ProviderQuotaAdmissionError
        | ProviderQuotaCoordinatorError
        | ProviderQuotaUnknownError
        | ProviderNoDataError
        | ProviderNotConfiguredError
        | ProviderResponseError,
    ) or _is_recoverable_provider_gap(exc)


def _exact_discovery_profile_candidate(
    profile: object,
    *,
    execution_provider: str | None,
    selected_provider: str,
    requested_symbol: str,
    allowed_types: set[str],
) -> tuple[InstrumentDiscoveryCandidate | None, bool]:
    if not isinstance(profile, InstrumentProfile):
        return None, False
    listing_matches = [
        listing
        for listing in (profile.listings or [])
        if _normalized_symbol_key(listing.provider_symbol) == requested_symbol
    ]
    identifiers = {
        identifier.identifier_type: identifier.identifier_value
        for identifier in (profile.identifiers or [])
    }
    if (
        str(profile.provider or "").strip().lower() != selected_provider
        or str(execution_provider or "").strip().lower() != selected_provider
        or _normalized_symbol_key(profile.symbol) != requested_symbol
        or _normalized_symbol_key(profile.canonical_symbol) != requested_symbol
        or not _profile_exact_match(profile, requested_symbol)
        or not listing_matches
        or choose_domain_key(identifiers) is None
    ):
        return None, False
    listing = sorted(listing_matches, key=lambda item: not item.is_primary)[0]
    candidate_type = str(profile.quote_type or listing.provider_instrument_type or "")
    if allowed_types and not _matches_search_type_filter(candidate_type, allowed_types):
        return None, True
    return (
        InstrumentDiscoveryCandidate(
            symbol=requested_symbol,
            name=str(profile.name or ""),
            exchange=str(listing.exchange_code or profile.exchange or ""),
            type=candidate_type,
            provider=selected_provider,
        ),
        True,
    )


def _profile_exact_match(profile: InstrumentProfile, requested_symbol: str) -> bool:
    requested = _normalized_symbol_key(requested_symbol)
    if not requested:
        return False
    candidates = {
        _normalized_symbol_key(profile.symbol),
        _normalized_symbol_key(profile.canonical_symbol),
        *{_normalized_symbol_key(listing.provider_symbol) for listing in (profile.listings or [])},
    }
    return requested in candidates


def _search_results_exact_match(results: list[dict], requested_symbol: str) -> bool:
    requested = _normalized_symbol_key(requested_symbol)
    return any(_normalized_symbol_key(item.get("symbol")) == requested for item in results)


def _exact_search_provider(results: list[dict], requested_symbol: str) -> str | None:
    requested = _normalized_symbol_key(requested_symbol)
    for item in results:
        if _normalized_symbol_key(item.get("symbol")) == requested:
            provider_name = item.get("provider")
            if isinstance(provider_name, str) and provider_name.strip():
                return provider_name.strip()
    return None


async def _find_existing_instrument_for_profile(
    db: AsyncSession,
    profile: InstrumentProfile,
) -> Instrument | None:
    for candidate in (
        _normalized_symbol_key(profile.canonical_symbol),
        _normalized_symbol_key(profile.symbol),
    ):
        if not candidate:
            continue
        rows = list(
            (
                await db.execute(
                    select(Instrument).where(Instrument.symbol == candidate).order_by(Instrument.id)
                )
            )
            .scalars()
            .all()
        )
        if len(rows) > 1:
            # Duplicate tickers: only a single row with a stable external
            # identity is a safe owner; otherwise ignore the weak ticker hint
            # and fall through to exact provider-scoped bindings.
            non_synthetic = [row for row in rows if not row.is_synthetic]
            stable = [row for row in non_synthetic if _instrument_has_stable_identity(row)]
            rows = stable if len(stable) == 1 else non_synthetic if len(non_synthetic) == 1 else []
        instrument = rows[0] if len(rows) == 1 else None
        if instrument is not None:
            return instrument

    data_source = await ensure_data_source(db, profile.provider)
    provider_bindings = [
        (_normalized_symbol_key(listing.provider_symbol), listing.exchange_code)
        for listing in (profile.listings or [])
        if _normalized_symbol_key(listing.provider_symbol)
    ]
    if not provider_bindings and _normalized_symbol_key(profile.symbol):
        provider_bindings.append((_normalized_symbol_key(profile.symbol), profile.exchange))

    for provider_symbol, exchange_code in provider_bindings:
        instrument = (
            await db.execute(
                select(Instrument)
                .join(
                    InstrumentProviderSymbol,
                    InstrumentProviderSymbol.instrument_id == Instrument.id,
                )
                .where(
                    InstrumentProviderSymbol.data_source_id == data_source.id,
                    InstrumentProviderSymbol.provider_symbol == provider_symbol,
                    InstrumentProviderSymbol.provider_exchange_code == exchange_code,
                )
            )
        ).scalar_one_or_none()
        if instrument is not None:
            return instrument

    return None


async def _create_from_provider(symbol: str, db: AsyncSession) -> Instrument | None:
    provider_results = await search_provider_instruments_async(db, symbol)
    if not _search_results_exact_match(provider_results, symbol):
        return None

    preferred_provider = _exact_search_provider(provider_results, symbol)
    profile = await get_provider_profile_async(
        db,
        symbol,
        provider_name=preferred_provider,
        persist=False,
    )
    if profile is None and preferred_provider is not None:
        profile = await get_provider_profile_async(db, symbol, persist=False)
    if profile is None:
        return None
    if not _profile_exact_match(profile, symbol):
        return None

    instrument = await _find_existing_instrument_for_profile(db, profile)
    try:
        instrument = await ingest_provider_profile(db, profile, instrument=instrument)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        instrument = await _find_existing_instrument_for_profile(db, profile)
        if instrument is None:
            raise

    if instrument is None:
        return None
    return await _reload_instrument_full(instrument.id, db)
