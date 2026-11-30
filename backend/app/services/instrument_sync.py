"""
Instrument sync service.

Three responsibilities:
  1. Seed:      Page through the configured discovery provider's universe and
                create/update Instrument rows.
  2. Bootstrap: Fetch stable identifiers for instruments that still lack one.
  3. Sync:      Refresh metadata for active instruments through the configured
                metadata provider.
"""

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.models.asset_class import AssetClass, InstrumentType
from app.models.instrument import EquityDetail, ForexDetail, FutureDetail, Instrument
from app.models.instrument_identity import InstrumentIdentifier, InstrumentIdentifierType
from app.models.instrument_stats import InstrumentStats
from app.models.instrument_sync_run import InstrumentSyncRun
from app.models.listing import InstrumentListing
from app.models.provider_runtime import ProviderCapability
from app.providers import provider_symbol_for_instrument
from app.providers.base import IdentifierRecord
from app.providers.errors import redact_provider_message
from app.services.exchange_catalog import (
    coerce_listing_lifecycle_at,
    normalize_exchange_mic,
    upsert_instrument_listing,
)
from app.services.instrument_mastering import (
    TYPE_MAP as _INSTRUMENT_TYPE_MAP,
)
from app.services.instrument_mastering import (
    ensure_external_identifier,
    ensure_internal_identifier,
    ingest_provider_profile,
    register_identifier,
    register_provider_symbol,
)
from app.services.instrument_reconciliation import record_discovery_ambiguities
from app.services.market_data_identity import (
    apply_domain_identity,
    choose_domain_key,
    normalize_identifier_value,
)
from app.services.provider_observations import store_universe_discovery_snapshot
from app.services.provider_runtime import execute_provider_call, resolve_provider_chain

logger = logging.getLogger(__name__)

# Discovery's supported scope is intentionally narrower than profile
# classification; share the taxonomy values without adding new scan families.
_QUOTE_TYPE_TAXONOMY = {
    code: _INSTRUMENT_TYPE_MAP[code]
    for code in (
        "EQUITY",
        "ETF",
        "ETN",
        "ETV",
        "MUTUALFUND",
        "INDEX",
        "CURRENCY",
        "CRYPTOCURRENCY",
        "FUTURE",
        "UNCLASSIFIED",
    )
}

# Caps concurrent outbound calls to external APIs platform-wide.
_IDENTIFIER_SEMAPHORE = asyncio.Semaphore(settings.PROVIDER_MAX_CONCURRENCY)
_METADATA_SEMAPHORE = asyncio.Semaphore(settings.PROVIDER_MAX_CONCURRENCY)

# ── Helpers ────────────────────────────────────────────────────────────────────


def _cap_tier(cap: float | None) -> str | None:
    if not cap:
        return None
    if cap >= 200_000_000_000:
        return "mega"
    if cap >= 10_000_000_000:
        return "large"
    if cap >= 2_000_000_000:
        return "mid"
    if cap >= 300_000_000:
        return "small"
    if cap >= 50_000_000:
        return "micro"
    return "nano"


async def _ensure_instrument_type(db: AsyncSession, asset_class_name: str, type_name: str) -> int:
    """Get-or-create AssetClass + InstrumentType; return InstrumentType.id."""
    ac = (
        await db.execute(select(AssetClass).where(AssetClass.name == asset_class_name))
    ).scalar_one_or_none()
    if not ac:
        ac = AssetClass(name=asset_class_name, description=asset_class_name)
        db.add(ac)
        await db.flush()

    it = (
        await db.execute(
            select(InstrumentType).where(
                InstrumentType.asset_class_id == ac.id,
                InstrumentType.name == type_name,
            )
        )
    ).scalar_one_or_none()
    if not it:
        it = InstrumentType(asset_class_id=ac.id, name=type_name, description=type_name)
        db.add(it)
        await db.flush()

    return it.id


def _seed_quote_type(row: dict, fallback: str) -> str:
    """Use a recognized row-level type when a provider returns mixed listings."""
    value = str(row.get("instrument_type") or "").strip().upper()
    if value in {"CS", "COMMON_STOCK", "COMMON STOCK", "STOCK", "EQUITIES"}:
        value = "EQUITY"
    if not value:
        return fallback
    return value if value in _QUOTE_TYPE_TAXONOMY else "UNCLASSIFIED"


# ── Seed ──────────────────────────────────────────────────────────────────────


def _parse_forex_pair(symbol: str) -> tuple[str, str] | None:
    """
    Attempt to extract base/quote currencies from a provider symbol.

    Common formats include "EURUSD=X" and "EUR/USD".
    Returns (base, quote) or None if the symbol cannot be parsed.
    """
    s = symbol.upper().replace("=X", "").replace("/", "")
    if len(s) == 6:
        return s[:3], s[3:]
    return None


def _first_present(payload: dict, *keys: str):
    for key in keys:
        value = payload.get(key)
        if value is not None:
            return value
    return None


def _listing_evidence(
    quote: dict,
    *,
    provider_name: str,
    observed_at: datetime,
) -> dict | None:
    """Keep provider-reported listing lifecycle fields with their provenance.

    Discovery feeds are observations, not authoritative point-in-time truth.  We
    therefore retain the raw status/date values on the provider binding instead
    of silently toggling the canonical instrument or listing state.
    """

    values = {
        "status": quote.get("status"),
        "ipo_date": quote.get("ipo_date"),
        "delisting_date": quote.get("delisting_date"),
    }
    if not any(value not in (None, "") for value in values.values()):
        return None
    return {
        **{key: value for key, value in values.items() if value not in (None, "")},
        "source": provider_name,
        "observed_at": observed_at.isoformat(),
        "evidence_role": "provider_listing_observation",
    }


def _seed_symbol_key(value: str | None) -> str:
    """Normalize a discovery ticker for matching within one provider page.

    This is deliberately only a comparison key.  The provider's original
    symbol remains in the listing/provider-symbol rows and in provenance.
    """

    return str(value or "").strip().upper()


_SEED_STABLE_IDENTIFIER_FIELDS: tuple[tuple[str, InstrumentIdentifierType], ...] = (
    ("figi", InstrumentIdentifierType.FIGI),
    ("composite_figi", InstrumentIdentifierType.COMPOSITE_FIGI),
    ("compositeFigi", InstrumentIdentifierType.COMPOSITE_FIGI),
    ("isin", InstrumentIdentifierType.ISIN),
    ("cusip", InstrumentIdentifierType.CUSIP),
    ("sedol", InstrumentIdentifierType.SEDOL),
)


def _seed_stable_identifiers(
    quote: dict,
) -> dict[InstrumentIdentifierType, str]:
    """Extract normalized security identifiers from a discovery observation."""

    identifiers: dict[InstrumentIdentifierType, str] = {}
    for field_name, identifier_type in _SEED_STABLE_IDENTIFIER_FIELDS:
        raw_value = quote.get(field_name)
        if raw_value in (None, ""):
            continue
        value = normalize_identifier_value(str(raw_value))
        if not value:
            continue
        previous = identifiers.get(identifier_type)
        if previous is not None and previous != value:
            # Two aliases for one identifier type disagree. Retain a sentinel
            # that the caller will treat as an ambiguous stable identity.
            identifiers[identifier_type] = ""
            continue
        identifiers[identifier_type] = value
    return identifiers


def _add_unique_stable_candidate(
    candidates: dict[tuple[InstrumentIdentifierType, str], Instrument],
    ambiguous: set[tuple[InstrumentIdentifierType, str]],
    key: tuple[InstrumentIdentifierType, str],
    instrument: Instrument,
) -> None:
    """Index an existing stable identifier only when it has one owner."""

    if key in ambiguous:
        return
    previous = candidates.get(key)
    if previous is None:
        candidates[key] = instrument
    elif previous is not instrument:
        candidates.pop(key, None)
        ambiguous.add(key)


def _add_unique_seed_candidate(
    candidates: dict[tuple[str, str | None, int], Instrument],
    ambiguous: set[tuple[str, str | None, int]],
    key: tuple[str, str | None, int],
    instrument: Instrument,
) -> None:
    """Index an existing listing only when the comparison key is unique.

    A duplicate key is an identity ambiguity, not permission to pick the first
    row returned by the database.  Ambiguous keys are kept out of promotion by
    ``seed_universe`` and remain available in the discovery snapshot for a
    separate reconciliation decision.
    """

    if key in ambiguous:
        return
    previous = candidates.get(key)
    if previous is None:
        candidates[key] = instrument
    elif previous is not instrument:
        candidates.pop(key, None)
        ambiguous.add(key)


async def _upsert_listing(
    db: AsyncSession,
    instrument: Instrument,
    symbol: str,
    currency: str | None,
    exchange_code: str | None,
    *,
    effective_at: datetime | None = None,
    known_at: datetime | None = None,
    delisted_at: datetime | None = None,
    source: str | None = None,
) -> None:
    await upsert_instrument_listing(
        db,
        instrument,
        symbol,
        exchange_code=exchange_code,
        currency=currency,
        is_primary=True,
        reactivate_existing=False,
        effective_at=effective_at,
        known_at=known_at,
        delisted_at=delisted_at,
        source=source,
        provenance={"lifecycle_observation": True} if source else None,
    )


async def _upsert_stats(
    db: AsyncSession,
    instrument: Instrument,
    q: dict,
    *,
    source_provider: str,
) -> None:
    stats_values = {
        "week52_high": q.get("fiftyTwoWeekHigh"),
        "week52_low": q.get("fiftyTwoWeekLow"),
        "avg_volume_30d": _first_present(
            q,
            "averageDailyVolume3Month",
            "averageDailyVolume10Day",
            "averageVolume",
            "regularMarketVolume",
        ),
        "pe_ratio": _first_present(q, "trailingPE", "forwardPE"),
        "market_cap": q.get("marketCap"),
        "beta": q.get("beta"),
        "dividend_yield": q.get("dividendYield"),
    }
    if not any(value is not None for value in stats_values.values()):
        return

    stats = (
        await db.execute(
            select(InstrumentStats).where(InstrumentStats.instrument_id == instrument.id)
        )
    ).scalar_one_or_none()
    if stats is None:
        stats = InstrumentStats(instrument_id=instrument.id)
        db.add(stats)

    provenance = dict(stats.field_provenance or {})
    for attr, value in stats_values.items():
        if value is not None:
            setattr(stats, attr, value)
            provenance[attr] = {
                "source": source_provider,
                "fetched_at": datetime.now(UTC).isoformat(),
                "provider_symbol": instrument.symbol,
            }
    stats.field_provenance = provenance or None
    stats.computed_at = datetime.now(UTC)


SYNC_RUN_SOURCE_MAX_LENGTH = 255


async def _provider_chain_label(db: AsyncSession, capability: ProviderCapability) -> str:
    chain = await resolve_provider_chain(db, capability)
    label = ",".join(item.provider_name for item in chain) if chain else "none"
    # instrument_sync_run.source is varchar(255); never let a long chain fail the run.
    return label[:SYNC_RUN_SOURCE_MAX_LENGTH]


async def seed_universe(db: AsyncSession) -> dict:
    """
    Idempotent bootstrap of the configured instrument universe via the
    capability-routed discovery providers. The default chain is US venue
    focused; crypto providers may add non-US instruments where explicitly
    configured, but this function does not claim global market completeness.

    For every supported discovery type the provider is paged in batches
    of 250. Each page response contains all the metadata needed (name, sector,
    industry, country, exchange, currency, marketCap) so no per-instrument info
    call is required. Coverage and completeness remain provider- and
    entitlement-specific and are retained as discovery observations.

    Detail/listing/stat rows created per quote type:
      EQUITY / ETF / MUTUALFUND / INDEX → EquityDetail (sector, industry, …)
      CURRENCY                          → ForexDetail  (base/quote currencies)
      FUTURE                            → FutureDetail with best-effort fields
      all quote types                   → InstrumentListing + InstrumentStats when available

    Existing venue/type-qualified listings have their metadata updated; new
    venue/type combinations get a new Instrument row.  A venue-less legacy
    listing is enriched only when it is the sole unqualified candidate.
    Commits every page.
    """
    # Pre-resolve all InstrumentType IDs so we don't hit the DB per quote
    type_id_map: dict[str, int] = {}
    for qt, (asset_class, itype) in _QUOTE_TYPE_TAXONOMY.items():
        type_id_map[qt] = await _ensure_instrument_type(db, asset_class, itype)
    await db.commit()

    # Determine which quote types use EquityDetail
    _EQUITY_DETAIL_TYPES = {"EQUITY", "ETF", "MUTUALFUND", "INDEX"}

    # Pre-load venue/type-qualified candidates for cheap existence checks
    # (exclude synthetics).  A symbol alone is not a security identity: the
    # same ticker can be listed on multiple venues, and a provider can emit
    # the same ticker for different quote types.  Only unique listing keys may
    # be promoted; duplicate local keys remain ambiguous until reconciliation.
    existing_instruments = (
        (
            await db.execute(
                select(Instrument)
                .options(selectinload(Instrument.listings).selectinload(InstrumentListing.exchange))
                .where(Instrument.is_synthetic.is_(False))
            )
        )
        .scalars()
        .unique()
        .all()
    )
    existing_by_key: dict[tuple[str, str | None, int], Instrument] = {}
    ambiguous_keys: set[tuple[str, str | None, int]] = set()
    unqualified_by_symbol_type: dict[tuple[str, int], Instrument] = {}
    ambiguous_unqualified: set[tuple[str, int]] = set()
    known_venue_symbol_types: set[tuple[str, int]] = set()
    stable_owner_by_key: dict[tuple[InstrumentIdentifierType, str], Instrument] = {}
    ambiguous_stable_keys: set[tuple[InstrumentIdentifierType, str]] = set()
    domain_owner_by_key: dict[str, Instrument] = {}
    ambiguous_domain_keys: set[str] = set()

    for existing_instrument in existing_instruments:
        instrument_type_key = existing_instrument.instrument_type_id
        listings = list(existing_instrument.listings or [])
        if not listings:
            unqualified_key = (_seed_symbol_key(existing_instrument.symbol), instrument_type_key)
            if unqualified_key in ambiguous_unqualified:
                continue
            previous = unqualified_by_symbol_type.get(unqualified_key)
            if previous is None:
                unqualified_by_symbol_type[unqualified_key] = existing_instrument
            elif previous is not existing_instrument:
                unqualified_by_symbol_type.pop(unqualified_key, None)
                ambiguous_unqualified.add(unqualified_key)
            continue

        has_known_venue = False
        for listing in listings:
            exchange_mic = normalize_exchange_mic(
                listing.exchange.mic if listing.exchange is not None else None
            )
            listing_key = (
                _seed_symbol_key(listing.ticker),
                exchange_mic,
                instrument_type_key,
            )
            if exchange_mic is not None:
                has_known_venue = True
                known_venue_symbol_types.add((listing_key[0], instrument_type_key))
                _add_unique_seed_candidate(
                    existing_by_key,
                    ambiguous_keys,
                    listing_key,
                    existing_instrument,
                )

        # A legacy venue-less listing can be enriched once by a qualified
        # discovery row, but only while no known venue exists for that
        # instrument.  Two venue-less rows with the same symbol/type are also
        # ambiguous and must not be merged implicitly.
        if not has_known_venue:
            for listing in listings:
                unqualified_key = (_seed_symbol_key(listing.ticker), instrument_type_key)
                if unqualified_key in ambiguous_unqualified:
                    continue
                previous = unqualified_by_symbol_type.get(unqualified_key)
                if previous is None:
                    unqualified_by_symbol_type[unqualified_key] = existing_instrument
                elif previous is not existing_instrument:
                    unqualified_by_symbol_type.pop(unqualified_key, None)
                    ambiguous_unqualified.add(unqualified_key)

        if existing_instrument.domain_key:
            domain_key = str(existing_instrument.domain_key).strip().lower()
            previous_domain_owner = domain_owner_by_key.get(domain_key)
            if previous_domain_owner is None:
                domain_owner_by_key[domain_key] = existing_instrument
            elif previous_domain_owner is not existing_instrument:
                domain_owner_by_key.pop(domain_key, None)
                ambiguous_domain_keys.add(domain_key)

    existing_identifiers = (
        (
            await db.execute(
                select(InstrumentIdentifier)
                .options(selectinload(InstrumentIdentifier.instrument))
                .where(InstrumentIdentifier.is_active.is_(True))
            )
        )
        .scalars()
        .unique()
        .all()
    )
    for identifier in existing_identifiers:
        if identifier.identifier_type == InstrumentIdentifierType.INTERNAL:
            continue
        owner = identifier.instrument
        if owner is None or owner.is_synthetic:
            continue
        value = normalize_identifier_value(identifier.identifier_value)
        if not value:
            continue
        _add_unique_stable_candidate(
            stable_owner_by_key,
            ambiguous_stable_keys,
            (identifier.identifier_type, value),
            owner,
        )

    created = 0
    updated = 0
    discovery_chain = await resolve_provider_chain(db, ProviderCapability.UNIVERSE_DISCOVERY)
    if not discovery_chain:
        raise RuntimeError("No enabled universe discovery providers are available")

    for discovery in discovery_chain:
        discovery_provider = discovery.provider
        for quote_type in discovery_provider.supported_discovery_types():
            if quote_type not in type_id_map:
                raise ValueError(f"provider returned unsupported discovery type {quote_type!r}")
            offset = 0
            total = None
            seen_next_urls: set[str] = set()

            logger.info("seed_universe: scanning %s via %s…", quote_type, discovery.provider_name)

            while True:
                execution = await execute_provider_call(
                    db,
                    ProviderCapability.UNIVERSE_DISCOVERY,
                    f"discover_universe_page:{quote_type}:{offset}",
                    provider_name=discovery.provider_name,
                    invoke=lambda provider, _provider_symbol: provider.discover_universe_page(
                        quote_type, offset
                    ),
                    response_items=lambda result: len(result.get("quotes") or []),
                    treat_empty_as_failure=False,
                )
                page = execution.result
                page_provider_name = execution.provider_name
                await store_universe_discovery_snapshot(
                    db,
                    data_source_id=execution.data_source.id,
                    quote_type=quote_type,
                    offset=offset,
                    page=page,
                )
                # Persist the raw response before attempting identity
                # promotion. Discovery calls consume provider quota; a worker
                # interruption must not erase a page that was already
                # obtained. Promotion remains restart-safe because the page
                # snapshot is immutable evidence and the next invocation
                # replays the provider's exact pagination contract.
                await db.commit()
                validation_errors = page.get("validation_errors") or []
                if validation_errors:
                    raise ValueError(
                        "discovery provider response was retained but failed validation: "
                        + "; ".join(str(error) for error in validation_errors)
                    )
                raw_quotes = page.get("quotes")
                if raw_quotes is None:
                    raw_quotes = []
                if not isinstance(raw_quotes, list) or any(
                    not isinstance(quote, dict) for quote in raw_quotes
                ):
                    raise ValueError("discovery provider returned a malformed quotes page")
                quotes = list(raw_quotes)

                declared_total = page.get("total")
                if declared_total is not None:
                    if (
                        isinstance(declared_total, bool)
                        or not isinstance(declared_total, int)
                        or declared_total < 0
                    ):
                        raise ValueError("discovery provider returned an invalid total")
                    if total is None:
                        total = declared_total
                    elif total != declared_total:
                        raise ValueError("discovery provider changed its declared total")

                raw_next_offset = page.get("next_offset")
                if raw_next_offset is not None and (
                    isinstance(raw_next_offset, bool)
                    or not isinstance(raw_next_offset, int)
                    or raw_next_offset < 0
                ):
                    raise ValueError("discovery provider returned an invalid next_offset")
                if isinstance(raw_next_offset, int) and raw_next_offset <= offset:
                    raise ValueError("discovery provider returned a non-progressing next_offset")

                raw_next_url = page.get("next_url")
                if raw_next_url is not None and not isinstance(raw_next_url, str):
                    raise ValueError("discovery provider returned an invalid next_url")
                if isinstance(raw_next_url, str) and raw_next_url:
                    if raw_next_url in seen_next_urls:
                        raise ValueError("discovery provider repeated a pagination next_url")
                    seen_next_urls.add(raw_next_url)
                has_next_url = isinstance(raw_next_url, str) and bool(raw_next_url)
                complete = page.get("complete") is True
                if complete and (raw_next_offset is not None or has_next_url):
                    raise ValueError("discovery provider marked a page complete with continuation")

                await record_discovery_ambiguities(
                    db,
                    data_source_id=execution.data_source.id,
                    provider_symbol_rows=quotes,
                    quote_type=quote_type,
                    offset=offset,
                    observed_at=datetime.now(UTC),
                )

                if total is None:
                    logger.info(
                        "seed_universe: %s via %s total=%s",
                        quote_type,
                        discovery.provider_name,
                        total,
                    )

                if not quotes and not complete and raw_next_offset is None and not has_next_url:
                    raise ValueError(
                        "discovery provider returned an empty page without completion evidence"
                    )

                fetched_at = datetime.now(UTC)
                for q in quotes:
                    symbol = (q.get("symbol") or "").strip()
                    if not symbol:
                        continue

                    row_quote_type = _seed_quote_type(q, quote_type)
                    row_type_id = type_id_map[row_quote_type]

                    # Preserve the raw discovery snapshot, but never merge
                    # distinct issuers solely because their ticker matches.
                    if q.get("identity_ambiguity"):
                        logger.warning(
                            "seed_universe: ambiguous issuer for %s via %s; "
                            "retaining discovery snapshot without promotion",
                            symbol,
                            page_provider_name,
                        )
                        continue

                    name = q.get("longName") or q.get("shortName") or q.get("displayName") or symbol
                    currency = q.get("currency")
                    exchange = q.get("exchange") or q.get("fullExchangeName")

                    symbol_key = _seed_symbol_key(symbol)
                    exchange_mic = normalize_exchange_mic(exchange)
                    qualified_key = (symbol_key, exchange_mic, row_type_id)
                    symbol_type_key = (symbol_key, row_type_id)

                    stable_identifiers = _seed_stable_identifiers(q)
                    stable_identifier_conflict = any(
                        not value for value in stable_identifiers.values()
                    )
                    stable_owner_candidates: set[Instrument] = set()
                    stable_key_ambiguous = stable_identifier_conflict
                    for identifier_type, identifier_value in stable_identifiers.items():
                        if not identifier_value:
                            continue
                        stable_key = (identifier_type, identifier_value)
                        if stable_key in ambiguous_stable_keys:
                            stable_key_ambiguous = True
                            continue
                        owner = stable_owner_by_key.get(stable_key)
                        if owner is not None:
                            stable_owner_candidates.add(owner)

                    stable_values = {
                        identifier_type: identifier_value
                        for identifier_type, identifier_value in stable_identifiers.items()
                        if identifier_value
                    }
                    observed_domain_key = choose_domain_key(stable_values)
                    if observed_domain_key is not None:
                        observed_domain_key = observed_domain_key.lower()
                        if observed_domain_key in ambiguous_domain_keys:
                            stable_key_ambiguous = True
                        else:
                            owner = domain_owner_by_key.get(observed_domain_key)
                            if owner is not None:
                                stable_owner_candidates.add(owner)

                    if stable_key_ambiguous or len(stable_owner_candidates) > 1:
                        logger.warning(
                            "seed_universe: conflicting stable identity for %s via %s; "
                            "retaining discovery snapshot without promotion",
                            symbol,
                            page_provider_name,
                        )
                        continue
                    stable_owner = next(iter(stable_owner_candidates), None)

                    # Prefer an exact venue/type match.  A venue-less legacy
                    # listing may be enriched only when it is the sole
                    # unqualified candidate and no known venue already claims
                    # this symbol/type.  Never fall back from one known venue
                    # to another, and never select an arbitrary duplicate.
                    inst = existing_by_key.get(qualified_key)
                    if qualified_key in ambiguous_keys and stable_owner is None:
                        logger.warning(
                            "seed_universe: local identity ambiguity for %s (%s/%s); "
                            "retaining discovery snapshot without promotion",
                            symbol,
                            exchange or "unknown venue",
                            quote_type,
                        )
                        continue
                    if stable_owner is not None and stable_owner.instrument_type_id != row_type_id:
                        logger.warning(
                            "seed_universe: stable identity for %s belongs to a different "
                            "instrument type; retaining discovery snapshot without promotion",
                            symbol,
                        )
                        continue
                    if inst is not None and stable_owner is not None and inst is not stable_owner:
                        logger.warning(
                            "seed_universe: venue and stable identity disagree for %s via %s; "
                            "retaining discovery snapshot without promotion",
                            symbol,
                            page_provider_name,
                        )
                        continue
                    if stable_owner is not None:
                        inst = stable_owner
                    if (
                        inst is None
                        and not stable_identifiers
                        and symbol_type_key not in ambiguous_unqualified
                    ):
                        if exchange_mic is None or symbol_type_key not in known_venue_symbol_types:
                            inst = unqualified_by_symbol_type.get(symbol_type_key)

                    if inst is None:
                        inst = Instrument(
                            symbol=symbol,
                            name=name,
                            instrument_type_id=row_type_id,
                            currency=currency,
                            is_active=True,
                        )
                        db.add(inst)
                        await db.flush()
                        _add_unique_seed_candidate(
                            existing_by_key,
                            ambiguous_keys,
                            qualified_key,
                            inst,
                        )
                        if exchange_mic is None:
                            unqualified_by_symbol_type[symbol_type_key] = inst
                        else:
                            known_venue_symbol_types.add(symbol_type_key)
                        created += 1
                    else:
                        if name:
                            inst.name = name
                        if currency:
                            inst.currency = currency
                        inst.instrument_type_id = row_type_id
                        # Discovery is evidence, not canonical lifecycle truth.  In
                        # particular, a provider row may carry a delisted/inactive
                        # status; never silently reactivate an existing instrument
                        # merely because it was returned by a discovery page.  A
                        # separate reconciliation decision must change is_active.

                    provenance = dict(inst.field_provenance or {})
                    provenance["symbol"] = {
                        "source": page_provider_name,
                        "fetched_at": fetched_at.isoformat(),
                        "provider_symbol": symbol,
                    }
                    if name:
                        provenance["name"] = {
                            "source": page_provider_name,
                            "fetched_at": fetched_at.isoformat(),
                            "provider_symbol": symbol,
                        }
                    if currency:
                        provenance["currency"] = {
                            "source": page_provider_name,
                            "fetched_at": fetched_at.isoformat(),
                            "provider_symbol": symbol,
                        }
                    inst.field_provenance = provenance

                    await _upsert_listing(
                        db,
                        inst,
                        symbol,
                        currency,
                        exchange,
                        effective_at=coerce_listing_lifecycle_at(q.get("ipo_date")),
                        known_at=fetched_at,
                        delisted_at=coerce_listing_lifecycle_at(q.get("delisting_date")),
                        source=page_provider_name,
                    )
                    # Make the just-observed venue/type key available to later
                    # rows in this run.  This is essential when a legacy
                    # venue-less listing was enriched: a following row for a
                    # different venue must create a distinct instrument.
                    _add_unique_seed_candidate(
                        existing_by_key,
                        ambiguous_keys,
                        qualified_key,
                        inst,
                    )
                    if exchange_mic is not None:
                        known_venue_symbol_types.add(symbol_type_key)
                    listing_evidence = _listing_evidence(
                        q,
                        provider_name=page_provider_name,
                        observed_at=fetched_at,
                    )
                    if listing_evidence:
                        provenance["listing_evidence"] = listing_evidence
                        inst.field_provenance = provenance
                    provider_extra_data: dict = {}
                    if listing_evidence:
                        provider_extra_data["listing_evidence"] = listing_evidence
                    if q.get("sec_cik") is not None:
                        provider_extra_data.update(
                            {
                                "sec_cik": q.get("sec_cik"),
                                "exchange_evidence": "sec_company_tickers_exchange",
                            }
                        )
                    await register_provider_symbol(
                        db,
                        inst,
                        page_provider_name,
                        symbol,
                        provider_exchange_code=exchange,
                        provider_instrument_type=row_quote_type,
                        currency=currency,
                        is_primary=True,
                        extra_data=provider_extra_data or None,
                        reactivate_existing=False,
                        effective_at=coerce_listing_lifecycle_at(q.get("ipo_date")),
                        known_at=fetched_at,
                        delisted_at=coerce_listing_lifecycle_at(q.get("delisting_date")),
                    )
                    for index, (identifier_type, identifier_value) in enumerate(
                        stable_values.items()
                    ):
                        await register_identifier(
                            db,
                            inst,
                            page_provider_name,
                            IdentifierRecord(
                                identifier_type=identifier_type.value,
                                identifier_value=identifier_value,
                                is_primary=index == 0,
                                source=page_provider_name,
                                raw_payload=dict(q),
                            ),
                        )
                    if stable_values and not inst.domain_key:
                        await apply_domain_identity(
                            db,
                            inst,
                            identifiers=stable_values,
                            provider_name=page_provider_name,
                            provider_symbol=symbol,
                            exchange_mic=exchange_mic,
                            candidate_payload=q,
                        )
                    for identifier_type, identifier_value in stable_values.items():
                        _add_unique_stable_candidate(
                            stable_owner_by_key,
                            ambiguous_stable_keys,
                            (identifier_type, identifier_value),
                            inst,
                        )
                    if (
                        observed_domain_key is not None
                        and observed_domain_key not in ambiguous_domain_keys
                    ):
                        previous_domain_owner = domain_owner_by_key.get(observed_domain_key)
                        if previous_domain_owner is None or previous_domain_owner is inst:
                            domain_owner_by_key[observed_domain_key] = inst
                        else:
                            domain_owner_by_key.pop(observed_domain_key, None)
                            ambiguous_domain_keys.add(observed_domain_key)
                    await _upsert_stats(db, inst, q, source_provider=page_provider_name)
                    await ensure_internal_identifier(db, inst)

                    if row_quote_type in _EQUITY_DETAIL_TYPES:
                        ed = (
                            await db.execute(
                                select(EquityDetail).where(EquityDetail.instrument_id == inst.id)
                            )
                        ).scalar_one_or_none()
                        if ed is None:
                            ed = EquityDetail(instrument_id=inst.id)
                            db.add(ed)

                        ed.sector = q.get("sector") or q.get("sectorDisplay") or ed.sector
                        ed.industry = q.get("industry") or q.get("industryDisplay") or ed.industry
                        ed.country = q.get("country") or ed.country
                        ed.exchange_mic = exchange or ed.exchange_mic
                        ed.market_cap_tier = _cap_tier(q.get("marketCap")) or ed.market_cap_tier
                        field_provenance = dict(ed.field_provenance or {})
                        for field_name, value in [
                            ("sector", q.get("sector") or q.get("sectorDisplay")),
                            ("industry", q.get("industry") or q.get("industryDisplay")),
                            ("country", q.get("country")),
                            ("exchange_mic", exchange),
                            ("market_cap_tier", _cap_tier(q.get("marketCap"))),
                        ]:
                            if value is not None:
                                field_provenance[field_name] = {
                                    "source": page_provider_name,
                                    "fetched_at": fetched_at.isoformat(),
                                    "provider_symbol": symbol,
                                }
                        ed.field_provenance = field_provenance or None

                    elif row_quote_type == "CURRENCY":
                        pair = _parse_forex_pair(symbol)
                        if pair:
                            fd = (
                                await db.execute(
                                    select(ForexDetail).where(ForexDetail.instrument_id == inst.id)
                                )
                            ).scalar_one_or_none()
                            if fd is None:
                                fd = ForexDetail(
                                    instrument_id=inst.id,
                                    base_currency=pair[0],
                                    quote_currency=pair[1],
                                )
                                db.add(fd)
                            field_provenance = dict(fd.field_provenance or {})
                            field_provenance["base_currency"] = {
                                "source": page_provider_name,
                                "fetched_at": fetched_at.isoformat(),
                                "provider_symbol": symbol,
                            }
                            field_provenance["quote_currency"] = {
                                "source": page_provider_name,
                                "fetched_at": fetched_at.isoformat(),
                                "provider_symbol": symbol,
                            }
                            fd.field_provenance = field_provenance

                    elif row_quote_type == "FUTURE":
                        fut = (
                            await db.execute(
                                select(FutureDetail).where(FutureDetail.instrument_id == inst.id)
                            )
                        ).scalar_one_or_none()
                        if fut is None:
                            fut = FutureDetail(instrument_id=inst.id)
                            db.add(fut)

                        fut.underlying_name = name or fut.underlying_name
                        fut.is_continuous = symbol.endswith("=F") or fut.is_continuous
                        field_provenance = dict(fut.field_provenance or {})
                        if name:
                            field_provenance["underlying_name"] = {
                                "source": page_provider_name,
                                "fetched_at": fetched_at.isoformat(),
                                "provider_symbol": symbol,
                            }
                        if symbol.endswith("=F"):
                            field_provenance["is_continuous"] = {
                                "source": page_provider_name,
                                "fetched_at": fetched_at.isoformat(),
                                "provider_symbol": symbol,
                            }
                        fut.field_provenance = field_provenance or None

                    updated += 1

                await db.commit()
                logger.info(
                    "seed_universe: %s via %s offset=%d/%s created=%d updated=%d",
                    quote_type,
                    page_provider_name,
                    offset + len(quotes),
                    total,
                    created,
                    updated,
                )

                page_end_offset = offset + len(quotes)
                continue_after_page = False
                if isinstance(raw_next_offset, int):
                    if raw_next_offset > page_end_offset:
                        raise ValueError("discovery provider pagination skipped rows between pages")
                    offset = raw_next_offset
                    continue_after_page = True
                elif has_next_url:
                    if not quotes:
                        raise ValueError(
                            "discovery provider returned a continuation after an empty page"
                        )
                    offset = page_end_offset
                    continue_after_page = True
                elif total is not None:
                    if page_end_offset >= total:
                        break
                    if quotes:
                        # Offset paging is the discovery protocol's own
                        # contract (``discover_universe_page(type, offset)``):
                        # a provider that declares a total without a cursor
                        # (Alpaca) is asked for the next offset, exactly as
                        # market_universe does. Empty, repeated or
                        # total-changing pages are still rejected.
                        offset = page_end_offset
                        continue_after_page = True
                    else:
                        raise ValueError(
                            "discovery provider omitted pagination before declared total"
                        )
                elif complete:
                    break
                else:
                    raise ValueError("discovery provider omitted total and completion evidence")

                if continue_after_page:
                    await asyncio.sleep(settings.INSTRUMENT_DISCOVERY_PAGE_DELAY_SECONDS)
                    continue

    logger.info("seed_universe complete: created=%d  updated=%d", created, updated)
    return {"created": created, "updated": updated, "total": created + updated}


# ── Bootstrap ─────────────────────────────────────────────────────────────────


async def bootstrap_isins(
    db: AsyncSession, limit: int | None = None, *, deadline: float | None = None
) -> dict:
    """
    Populate the primary stable identifier for every active instrument that doesn't have one.

    Rate-limited via _IDENTIFIER_SEMAPHORE + a small sleep between calls.
    Safe to run multiple times — already-populated rows are skipped.
    """
    stmt = select(Instrument).where(
        (Instrument.primary_identifier_value.is_(None))
        | (Instrument.primary_identifier_type == "internal"),
        Instrument.is_active.is_(True),
        Instrument.is_synthetic.is_(False),
    )
    stmt = stmt.order_by(func.random())
    if limit is not None:
        stmt = stmt.limit(limit)
    result = await db.execute(stmt)
    instruments = list(result.scalars().all())

    logger.info("Bootstrap: fetching stable IDs for %d instruments", len(instruments))
    updated = 0
    skipped = 0

    for inst in instruments:
        if deadline is not None and time.monotonic() >= deadline:
            logger.info("Bootstrap stopped at its time budget")
            break
        async with _IDENTIFIER_SEMAPHORE:
            before_identifier = inst.primary_identifier_value
            before_type = inst.primary_identifier_type
            changed = await ensure_external_identifier(db, inst)
            await asyncio.sleep(settings.INSTRUMENT_IDENTIFIER_DELAY_SECONDS)

        if (
            not changed
            and inst.primary_identifier_value == before_identifier
            and inst.primary_identifier_type == before_type
        ):
            skipped += 1
            continue

        await ensure_internal_identifier(db, inst)
        updated += 1

        if (updated + skipped) % 50 == 0:
            await db.commit()
            logger.info("Bootstrap progress: %d updated, %d skipped", updated, skipped)

    await db.commit()
    logger.info(
        "Bootstrap complete: %d updated, %d skipped / %d total",
        updated,
        skipped,
        len(instruments),
    )
    return {"updated": updated, "skipped": skipped, "total": len(instruments)}


# ── Sync ─────────────────────────────────────────────────────────────────────


# Commit metadata sync progress this often, so an interrupted pass keeps the
# profiles it already paid provider quota for.
_METADATA_SYNC_COMMIT_EVERY = 25


async def sync_instruments(
    db: AsyncSession, limit: int | None = None, *, deadline: float | None = None
) -> dict:
    """
    Refresh metadata for all active instruments via the configured metadata provider.

    If the metadata provider returns no data, we do not immediately deactivate
    the instrument. Transient provider failures happen, so the sync remains conservative.

    Instruments are ordered stalest first. ``deadline`` (``time.monotonic()``)
    ends the pass early; progress is committed as it goes, and the next pass
    starts from the instruments this one did not reach.
    """
    stmt = (
        select(Instrument)
        .options(selectinload(Instrument.provider_symbols))
        .outerjoin(InstrumentStats, InstrumentStats.instrument_id == Instrument.id)
        .where(
            Instrument.is_active.is_(True),
            Instrument.is_synthetic.is_(False),
        )
        .order_by(InstrumentStats.computed_at.nullsfirst(), Instrument.updated_at, Instrument.id)
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    result = await db.execute(stmt)
    instruments = list(result.scalars().all())

    deactivated = 0
    updated = 0
    processed = 0
    truncated = False

    for inst in instruments:
        if deadline is not None and time.monotonic() >= deadline:
            truncated = True
            break
        if processed and processed % _METADATA_SYNC_COMMIT_EVERY == 0:
            await db.commit()
        processed += 1
        async with _METADATA_SEMAPHORE:
            try:
                execution = await execute_provider_call(
                    db,
                    ProviderCapability.INSTRUMENT_METADATA,
                    # Keep the runtime operation name identical to the
                    # provider contract and availability probe.  The sync
                    # task is a workload, not a distinct upstream endpoint;
                    # using a private name here bypassed the reviewed
                    # ``get_instrument_profile`` cost/entitlement entry for
                    # several providers and made the call fail closed for the
                    # wrong reason.
                    "get_instrument_profile",
                    instrument_id=inst.id,
                    usage_identity=lambda provider_name: provider_symbol_for_instrument(
                        inst, provider_name
                    ),
                    invoke=lambda provider, _provider_symbol: provider.get_instrument_profile(
                        provider_symbol_for_instrument(inst, provider.name)
                    ),
                    response_items=lambda result: 1 if result is not None else 0,
                    treat_empty_as_failure=True,
                )
                profile = execution.result
            except Exception as exc:
                logger.info(
                    "No metadata refresh available for %s: %s",
                    inst.symbol,
                    redact_provider_message(exc)[:1000],
                )
                profile = None
            await asyncio.sleep(settings.INSTRUMENT_METADATA_DELAY_SECONDS)

        if profile is None:
            continue
        info = profile.raw_payload or {}

        has_price = (
            profile.extra.get("regular_market_price") is not None
            or profile.extra.get("current_price") is not None
            or profile.extra.get("previous_close") is not None
        )
        if not has_price:
            logger.info("No price data for %s — may be delisted", inst.symbol)
            continue

        changed = False
        new_name = info.get("longName") or info.get("shortName")
        if new_name and new_name != inst.name:
            logger.info("Name update: %s '%s' → '%s'", inst.symbol, inst.name, new_name)
            inst.name = new_name
            changed = True

        if info.get("currency") and info["currency"] != inst.currency:
            inst.currency = info["currency"]
            changed = True

        await db.flush()
        await ingest_provider_profile(db, profile, instrument=inst)
        await ensure_internal_identifier(db, inst)

        quote_type = (info.get("quoteType") or "").upper()
        if quote_type in {"EQUITY", "ETF", "MUTUALFUND", "INDEX", ""}:
            ed = (
                await db.execute(select(EquityDetail).where(EquityDetail.instrument_id == inst.id))
            ).scalar_one_or_none()
            if ed is None:
                ed = EquityDetail(instrument_id=inst.id)
                db.add(ed)

            for attr, key in [
                ("sector", "sector"),
                ("industry", "industry"),
                ("country", "country"),
                ("website", "website"),
            ]:
                val = info.get(key)
                if val and val != getattr(ed, attr):
                    setattr(ed, attr, val)
                    changed = True

            cap_tier = _cap_tier(info.get("marketCap"))
            if cap_tier and cap_tier != ed.market_cap_tier:
                ed.market_cap_tier = cap_tier
                changed = True

            employees = info.get("fullTimeEmployees")
            if employees and employees != ed.employees:
                ed.employees = employees
                changed = True

        elif quote_type == "CURRENCY":
            pair = _parse_forex_pair(inst.symbol)
            if pair:
                fd = (
                    await db.execute(
                        select(ForexDetail).where(ForexDetail.instrument_id == inst.id)
                    )
                ).scalar_one_or_none()
                if fd is None:
                    db.add(
                        ForexDetail(
                            instrument_id=inst.id,
                            base_currency=pair[0],
                            quote_currency=pair[1],
                        )
                    )
                    changed = True

        elif quote_type == "FUTURE":
            fut = (
                await db.execute(select(FutureDetail).where(FutureDetail.instrument_id == inst.id))
            ).scalar_one_or_none()
            if fut is None:
                fut = FutureDetail(instrument_id=inst.id)
                db.add(fut)
                changed = True
            fut.underlying_name = new_name or fut.underlying_name
            fut.is_continuous = inst.symbol.endswith("=F") or fut.is_continuous

        if changed:
            updated += 1

    await db.commit()
    logger.info(
        "Sync complete: %d updated, %d deactivated, %d processed / %d instruments%s",
        updated,
        deactivated,
        processed,
        len(instruments),
        " (stopped at its time budget)" if truncated else "",
    )
    return {
        "updated": updated,
        "deactivated": deactivated,
        "total": len(instruments),
        "processed": processed,
        "truncated": truncated,
    }


# ── Run tracking ─────────────────────────────────────────────────────────────

_STALE_RUN_ERROR = (
    "abandoned: no finish recorded within {seconds}s of start (worker killed or job cancelled)"
)


def _run_close_session():
    """Fresh session used to close a run row when the job's own session is unusable."""
    from app.database import AsyncSessionLocal

    return AsyncSessionLocal()


async def _close_run_in_fresh_session(run_id: int, status: str, error: str) -> None:
    """Mark a still-running row closed using a brand-new session.

    The job's own session may be mid-statement (cancelled) or in a failed
    transaction, so it must not be reused.
    """
    async with _run_close_session() as session:
        await session.execute(
            update(InstrumentSyncRun)
            .where(InstrumentSyncRun.id == run_id, InstrumentSyncRun.status == "running")
            .values(status=status, finished_at=datetime.now(UTC), error=error[:4000])
        )
        await session.commit()


async def reap_stale_sync_runs(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Close ``running`` rows older than the stale threshold as ``failed``.

    Idempotent and bounded: only rows still ``running`` with no ``finished_at``
    and a ``started_at`` older than ``INSTRUMENT_SYNC_RUN_STALE_AFTER_SECONDS``
    are touched, so a legitimately active run is never closed. Returns the count.
    """
    seconds = max(int(settings.INSTRUMENT_SYNC_RUN_STALE_AFTER_SECONDS), 0)
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(seconds=seconds)
    result = await db.execute(
        update(InstrumentSyncRun)
        .where(
            InstrumentSyncRun.status == "running",
            InstrumentSyncRun.finished_at.is_(None),
            InstrumentSyncRun.started_at < cutoff,
        )
        .values(
            status="failed",
            finished_at=current,
            error=_STALE_RUN_ERROR.format(seconds=seconds),
        )
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    count = int(result.rowcount or 0)
    if count:
        logger.warning("Reaped %d stale instrument sync run(s) older than %ds", count, seconds)
    return count


async def reap_stale_sync_runs_safely() -> int:
    """Startup/maintenance wrapper: never raises, uses its own session."""
    try:
        async with _run_close_session() as session:
            return await reap_stale_sync_runs(session)
    except Exception:
        logger.warning("Stale instrument sync run reaper failed", exc_info=True)
        return 0


async def run_tracked_sync(
    db: AsyncSession,
    operation: str,
    *,
    limit: int | None = None,
    deadline: float | None = None,
) -> dict:
    """Run an instrument maintenance operation and persist an audit record.

    The row is always closed: ``completed`` on success, ``failed`` on any
    exception, and ``cancelled`` when the task is cancelled (arq job timeout or
    worker shutdown), via a shielded write on a fresh session.
    """
    # Opportunistic, idempotent cleanup of runs abandoned by earlier kills.
    try:
        await reap_stale_sync_runs(db)
    except Exception:
        await db.rollback()
        logger.warning("Stale instrument sync run reap failed", exc_info=True)

    run = InstrumentSyncRun(
        operation=operation,
        source=(
            await _provider_chain_label(db, ProviderCapability.UNIVERSE_DISCOVERY)
            if operation == "seed-universe"
            else await _provider_chain_label(db, ProviderCapability.INSTRUMENT_IDENTIFIERS)
            if operation == "bootstrap-ids"
            else await _provider_chain_label(db, ProviderCapability.INSTRUMENT_METADATA)
        ),
        status="running",
        started_at=datetime.now(UTC),
    )
    db.add(run)
    await db.commit()
    run_id = run.id

    try:
        if operation == "seed-universe":
            result = await seed_universe(db)
        elif operation == "sync-instruments":
            result = await sync_instruments(db, limit=limit, deadline=deadline)
        elif operation == "bootstrap-ids":
            result = await bootstrap_isins(db, limit=limit, deadline=deadline)
        else:
            raise ValueError(f"Unknown instrument sync operation: {operation}")

        run.status = "completed"
        run.finished_at = datetime.now(UTC)
        run.created_count = int(result.get("created", 0) or 0)
        run.updated_count = int(result.get("updated", 0) or 0)
        run.skipped_count = int(result.get("skipped", 0) or 0)
        run.total_count = int(result.get("total", 0) or 0)
        run.metrics = result
        await db.commit()
        return {"run_id": run_id, **result}
    except Exception as exc:
        error = redact_provider_message(exc)[:4000]
        try:
            # A session left in a failed transaction raises on commit; the
            # fresh-session fallback below then closes the row.
            run.status = "failed"
            run.finished_at = datetime.now(UTC)
            run.error = error
            await db.commit()
        except BaseException:
            await asyncio.shield(_close_run_in_fresh_session(run_id, "failed", error))
        raise
    except BaseException as exc:  # CancelledError / KeyboardInterrupt are not Exception
        message = f"cancelled: {type(exc).__name__} (job timeout or worker shutdown)"
        try:
            await asyncio.shield(_close_run_in_fresh_session(run_id, "cancelled", message))
        except BaseException:
            logger.error("Could not close instrument sync run %s on cancel", run_id, exc_info=True)
        raise
