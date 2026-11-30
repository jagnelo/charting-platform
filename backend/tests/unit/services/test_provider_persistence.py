from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models.data_source import DataSource
from app.models.exchange import Exchange
from app.models.instrument import EquityDetail, Instrument
from app.models.instrument_identity import InstrumentIdentifier, InstrumentIdentifierType
from app.models.listing import InstrumentListing
from app.models.market_data_foundation import Issuer
from app.models.provider_observation import (
    InstrumentIdentifierSnapshot,
    InstrumentProfileSnapshot,
    InstrumentSearchSnapshot,
    LatestPriceSnapshot,
    UniverseDiscoverySnapshot,
)
from app.models.provider_runtime import ProviderCapability, ProviderHealthState, ProviderPolicy
from app.providers.base import IdentifierRecord, InstrumentProfile, ProviderSearchResult
from app.services import instrument_mastering, instrument_sync, market_data, provider_observations
from app.services.provider_quota_coordinator import ProviderQuotaAdmissionError
from app.services.provider_runtime import (
    ProviderExecutionResult,
    ProviderQuotaUnknownError,
    ResolvedProvider,
)
from tests.unit.conftest import AsyncSessionAdapter


@pytest.mark.asyncio
async def test_profile_classification_system_is_retained_in_detail_provenance(
    db, instrument, monkeypatch
):
    profile = InstrumentProfile(
        provider="edgar",
        symbol=instrument.symbol,
        canonical_symbol=instrument.symbol,
        name=instrument.name,
        currency="USD",
        quote_type="EQUITY",
        exchange="NASDAQ",
        extra={
            "sector": "Semiconductors",
            "industry": "Semiconductors",
            "classification_system": "SEC_SIC",
        },
    )

    async def _no_provider_scores(*_args, **_kwargs):
        return []

    monkeypatch.setattr(instrument_mastering, "resolve_provider_chain", _no_provider_scores)
    await instrument_mastering.ingest_provider_profile(
        AsyncSessionAdapter(db), profile, instrument=instrument
    )
    detail = db.execute(
        select(EquityDetail).where(EquityDetail.instrument_id == instrument.id)
    ).scalar_one()

    assert detail.field_provenance["sector"]["classification_system"] == "SEC_SIC"
    assert detail.field_provenance["industry"]["classification_system"] == "SEC_SIC"


@pytest.mark.asyncio
async def test_identifier_snapshot_retains_provider_rows_without_changing_projection(
    db, instrument
):
    data_source = DataSource(name="openfigi", is_active=True)
    db.add(data_source)
    db.flush()
    snapshot = await provider_observations.store_identifier_snapshot(
        AsyncSessionAdapter(db),
        instrument_id=instrument.id,
        data_source_id=data_source.id,
        provider_symbol="AAPL",
        identifiers=[
            IdentifierRecord(
                identifier_type="FIGI",
                identifier_value="BBG000B9XRY4",
                is_primary=True,
                source="openfigi",
                extra_data={"exchange_code": "US"},
                raw_payload={"figi": "BBG000B9XRY4", "securityType": "Common Stock"},
            )
        ],
    )

    assert snapshot.payload["identifiers"][0]["identifier_value"] == "BBG000B9XRY4"
    assert snapshot.payload["identifiers"][0]["raw_payload"]["securityType"] == "Common Stock"


@pytest.mark.asyncio
async def test_profile_cik_is_attached_to_issuer_not_security_identity(db, instrument, monkeypatch):
    profile = InstrumentProfile(
        provider="edgar",
        symbol=instrument.symbol,
        canonical_symbol=instrument.symbol,
        name=instrument.name,
        currency="USD",
        quote_type="EQUITY",
        exchange="NASDAQ",
        identifiers=[IdentifierRecord(identifier_type="CIK", identifier_value="320193")],
        extra={"cik": 320193},
    )

    async def _no_provider_scores(*_args, **_kwargs):
        return []

    monkeypatch.setattr(instrument_mastering, "resolve_provider_chain", _no_provider_scores)
    await instrument_mastering.ingest_provider_profile(
        AsyncSessionAdapter(db), profile, instrument=instrument
    )

    issuer = db.execute(select(Issuer).where(Issuer.cik == "0000320193")).scalar_one()
    assert instrument.issuer_id == issuer.id
    assert issuer.domain_key == "cik:0000320193"
    assert (
        db.execute(
            select(InstrumentIdentifier).where(
                InstrumentIdentifier.instrument_id == instrument.id,
                InstrumentIdentifier.identifier_type == InstrumentIdentifierType.CIK,
            )
        ).scalar_one_or_none()
        is None
    )


def _resolved_provider(
    db,
    *,
    provider_name: str,
    capability: ProviderCapability,
    freshness_seconds: int = 300,
    provider: object | None = None,
) -> ResolvedProvider:
    data_source = DataSource(name=provider_name, is_active=True)
    db.add(data_source)
    db.flush()
    policy = ProviderPolicy(
        data_source_id=data_source.id,
        capability=capability,
        freshness_seconds=freshness_seconds,
        base_priority=10,
        tokens_per_minute=60,
        burst_capacity=15,
        max_concurrency=2,
        score_floor=Decimal("0"),
        score_ceiling=Decimal("100"),
        learned_weight=Decimal("0"),
        effective_score=Decimal("90"),
    )
    health = ProviderHealthState(
        data_source_id=data_source.id,
        capability=capability,
        observed_score=Decimal("90"),
    )
    return ResolvedProvider(
        provider_name=provider_name,
        provider=provider,
        data_source=data_source,
        policy=policy,
        health=health,
    )


@pytest.mark.asyncio
async def test_latest_price_fetch_persists_and_then_reuses_cache(db, instrument, monkeypatch):
    async_db = AsyncSessionAdapter(db)
    resolved = _resolved_provider(
        db, provider_name="yfinance", capability=ProviderCapability.LATEST_PRICE
    )
    execute_calls = 0

    async def _fake_resolve(*args, **kwargs):
        return [resolved]

    async def _fake_execute(*args, **kwargs):
        nonlocal execute_calls
        execute_calls += 1
        return ProviderExecutionResult(
            provider_name="yfinance",
            data_source=resolved.data_source,
            policy=resolved.policy,
            health=resolved.health,
            result=123.45,
            response_payloads=({"symbol": "AAPL", "price": "123.45"},),
        )

    monkeypatch.setattr(market_data, "resolve_provider_chain", _fake_resolve)
    monkeypatch.setattr(market_data, "execute_provider_call", _fake_execute)

    first = await market_data.get_current_price_async(async_db, instrument)
    second = await market_data.get_current_price_async(async_db, instrument)

    snapshots = db.execute(select(LatestPriceSnapshot)).scalars().all()
    assert first == pytest.approx(123.45)
    assert second == pytest.approx(123.45)
    assert execute_calls == 1
    assert len(snapshots) == 1
    assert float(snapshots[0].price) == pytest.approx(123.45)
    assert snapshots[0].payload == {
        "price": 123.45,
        "provider_response": {"symbol": "AAPL", "price": "123.45"},
        "provider_responses": [{"symbol": "AAPL", "price": "123.45"}],
    }


@pytest.mark.asyncio
async def test_latest_price_snapshot_preserves_all_provider_responses(db, instrument):
    resolved = _resolved_provider(
        db, provider_name="test-provider", capability=ProviderCapability.LATEST_PRICE
    )
    snapshot = await provider_observations.store_latest_price_snapshot(
        AsyncSessionAdapter(db),
        instrument_id=instrument.id,
        data_source_id=resolved.data_source.id,
        provider_symbol="AAPL",
        price=123.45,
        payloads=[
            {"page": 1, "price": "123.45"},
            {"page": 2, "price": "123.45"},
        ],
    )

    assert snapshot.payload == {
        "price": 123.45,
        "provider_responses": [
            {"page": 1, "price": "123.45"},
            {"page": 2, "price": "123.45"},
        ],
    }


@pytest.mark.asyncio
async def test_search_fetch_persists_and_then_reuses_cache(db, monkeypatch):
    async_db = AsyncSessionAdapter(db)
    yfinance = _resolved_provider(
        db, provider_name="yfinance", capability=ProviderCapability.INSTRUMENT_SEARCH
    )
    coingecko = _resolved_provider(
        db, provider_name="coingecko", capability=ProviderCapability.INSTRUMENT_SEARCH
    )
    execute_calls: list[str] = []

    selected_chain = [yfinance, coingecko]

    async def _fake_resolve(*args, **kwargs):
        return selected_chain

    async def _fake_execute(*args, provider_name=None, **kwargs):
        execute_calls.append(provider_name)
        if provider_name == "yfinance":
            results = [
                ProviderSearchResult(
                    symbol="NVDA",
                    name="NVIDIA",
                    exchange="NASDAQ",
                    instrument_type="Stock",
                    raw_payload={"symbol": "NVDA", "quoteType": "EQUITY", "assetId": "y-1"},
                )
            ]
            resolved = yfinance
        else:
            results = [
                ProviderSearchResult(
                    symbol="NVDA-USD",
                    name="NVIDIA Tokenized",
                    exchange="CoinGecko",
                    instrument_type="CRYPTOCURRENCY",
                    raw_payload={
                        "id": "nvidia-token",
                        "symbol": "nvda",
                        "name": "NVIDIA Tokenized",
                    },
                )
            ]
            resolved = coingecko
        return ProviderExecutionResult(
            provider_name=resolved.provider_name,
            data_source=resolved.data_source,
            policy=resolved.policy,
            health=resolved.health,
            result=results,
        )

    monkeypatch.setattr(market_data, "resolve_provider_chain", _fake_resolve)
    monkeypatch.setattr(market_data, "execute_provider_call", _fake_execute)

    first = await market_data.search_provider_instruments_async(async_db, "nvda")
    cached_outcomes: list[dict] = []
    second = await market_data.search_provider_instruments_async(
        async_db, "nvda", source_outcomes=cached_outcomes
    )

    snapshots = db.execute(select(InstrumentSearchSnapshot)).scalars().all()
    assert execute_calls == ["yfinance", "coingecko"]
    assert (
        first
        == second
        == [
            {
                "symbol": "NVDA",
                "name": "NVIDIA",
                "exchange": "NASDAQ",
                "type": "Stock",
                "provider": "yfinance",
            },
            {
                "symbol": "NVDA-USD",
                "name": "NVIDIA Tokenized",
                "exchange": "CoinGecko",
                "type": "CRYPTOCURRENCY",
                "provider": "coingecko",
            },
        ]
    )
    assert len(snapshots) == 2
    assert {snapshot.query for snapshot in snapshots} == {"nvda"}
    assert cached_outcomes == [
        {
            "provider": "yfinance",
            "capability": ProviderCapability.INSTRUMENT_SEARCH.value,
            "operation": "search_instruments",
            "status": "cache_hit",
            "reason_code": "fresh_search_snapshot",
            "result_count": 1,
        },
        {
            "provider": "coingecko",
            "capability": ProviderCapability.INSTRUMENT_SEARCH.value,
            "operation": "search_instruments",
            "status": "cache_hit",
            "reason_code": "fresh_search_snapshot",
            "result_count": 1,
        },
    ]

    selected_chain[:] = [coingecko]
    selected_outcomes: list[dict] = []
    selected = await market_data.search_provider_instruments_async(
        async_db, "nvda", source_outcomes=selected_outcomes
    )
    assert selected == [second[1]]
    assert selected_outcomes == [cached_outcomes[1]]
    assert execute_calls == ["yfinance", "coingecko"]
    assert snapshots[0].payload["results"][0]["raw_payload"]
    assert {
        snapshot.payload["results"][0]["raw_payload"].get("assetId")
        or snapshot.payload["results"][0]["raw_payload"].get("id")
        for snapshot in snapshots
    } == {"y-1", "nvidia-token"}


@pytest.mark.asyncio
async def test_uncached_search_reuses_startup_runtime_without_reseeding_per_provider(
    db, monkeypatch
):
    async_db = AsyncSessionAdapter(db)
    edgar = _resolved_provider(
        db, provider_name="edgar", capability=ProviderCapability.INSTRUMENT_SEARCH
    )
    massive = _resolved_provider(
        db, provider_name="massive", capability=ProviderCapability.INSTRUMENT_SEARCH
    )
    resolve_calls: list[dict] = []
    execute_calls: list[tuple[str, bool]] = []

    async def _uncached(*_args, **_kwargs):
        return None

    async def _resolve(_db, _capability, **kwargs):
        resolve_calls.append(kwargs)
        return [edgar, massive]

    async def _execute(_db, _capability, _operation, *, provider_name, seed_runtime, **_kwargs):
        execute_calls.append((provider_name, seed_runtime))
        provider = edgar if provider_name == "edgar" else massive
        symbol = "IGV" if provider_name == "massive" else "IGV-W"
        return ProviderExecutionResult(
            provider_name=provider_name,
            data_source=provider.data_source,
            policy=provider.policy,
            health=provider.health,
            result=[
                ProviderSearchResult(
                    symbol=symbol,
                    name="iShares Expanded Tech-Software Sector ETF",
                    exchange="ARCX" if provider_name == "massive" else "",
                    instrument_type="ETF",
                )
            ],
        )

    monkeypatch.setattr(market_data, "_fresh_search_from_cache", _uncached)
    monkeypatch.setattr(market_data, "resolve_provider_chain", _resolve)
    monkeypatch.setattr(market_data, "execute_provider_call", _execute)

    async def _store_snapshot(*_args, **_kwargs):
        return None

    monkeypatch.setattr(market_data, "store_search_snapshot", _store_snapshot)

    outcomes: list[dict] = []
    rows = await market_data.search_provider_instruments_async(
        async_db, "IGV", source_outcomes=outcomes
    )

    assert resolve_calls == [
        {
            "operation": "search_instruments",
            "provider_symbol": "IGV",
            "read_only": True,
        }
    ]
    assert execute_calls == [("edgar", False), ("massive", False)]
    assert [(row["symbol"], row["provider"], row["exchange"]) for row in rows] == [
        ("IGV", "massive", "ARCX"),
        ("IGV-W", "edgar", ""),
    ]
    assert [item["provider"] for item in outcomes] == ["edgar", "massive"]


@pytest.mark.asyncio
async def test_search_native_quota_window_is_held_with_known_retry(db, monkeypatch):
    async_db = AsyncSessionAdapter(db)
    resolved = _resolved_provider(
        db, provider_name="massive", capability=ProviderCapability.INSTRUMENT_SEARCH
    )
    retry_at = datetime.now(UTC) + timedelta(seconds=37)
    calls: list[str] = []

    async def _uncached(*_args, **_kwargs):
        return None

    async def _resolve(*_args, **_kwargs):
        return [resolved]

    async def _denied(*_args, provider_name=None, **_kwargs):
        calls.append(provider_name)
        raise ProviderQuotaAdmissionError("native request window is full", retry_at=retry_at)

    monkeypatch.setattr(market_data, "_fresh_search_from_cache", _uncached)
    monkeypatch.setattr(market_data, "resolve_provider_chain", _resolve)
    monkeypatch.setattr(market_data, "execute_provider_call", _denied)
    outcomes: list[dict] = []

    results = await market_data.search_provider_instruments_async(
        async_db, "XLB", source_outcomes=outcomes
    )

    assert results == []
    assert calls == ["massive"]
    assert outcomes == [
        {
            "provider": "massive",
            "capability": ProviderCapability.INSTRUMENT_SEARCH.value,
            "operation": "search_instruments",
            "status": "held",
            "reason_code": "provider_quota_admission_denied",
            "error_type": "ProviderQuotaAdmissionError",
            "retry_at": retry_at,
        }
    ]


@pytest.mark.asyncio
async def test_search_unexpected_provider_error_remains_failed(db, monkeypatch):
    async_db = AsyncSessionAdapter(db)
    resolved = _resolved_provider(
        db, provider_name="massive", capability=ProviderCapability.INSTRUMENT_SEARCH
    )

    async def _uncached(*_args, **_kwargs):
        return None

    async def _resolve(*_args, **_kwargs):
        return [resolved]

    async def _broken(*_args, **_kwargs):
        raise TypeError("implementation bug")

    monkeypatch.setattr(market_data, "_fresh_search_from_cache", _uncached)
    monkeypatch.setattr(market_data, "resolve_provider_chain", _resolve)
    monkeypatch.setattr(market_data, "execute_provider_call", _broken)
    outcomes: list[dict] = []

    results = await market_data.search_provider_instruments_async(
        async_db, "XLB", source_outcomes=outcomes
    )

    assert results == []
    assert outcomes == [
        {
            "provider": "massive",
            "capability": ProviderCapability.INSTRUMENT_SEARCH.value,
            "operation": "search_instruments",
            "status": "failed",
            "reason_code": "provider_request_failed",
            "error_type": "TypeError",
        }
    ]


@pytest.mark.asyncio
async def test_search_unknown_quota_contract_is_held_without_retry(db, monkeypatch):
    async_db = AsyncSessionAdapter(db)
    resolved = _resolved_provider(
        db, provider_name="massive", capability=ProviderCapability.INSTRUMENT_SEARCH
    )

    async def _uncached(*_args, **_kwargs):
        return None

    async def _resolve(*_args, **_kwargs):
        return [resolved]

    async def _unknown(*_args, **_kwargs):
        raise ProviderQuotaUnknownError("native reset contract is unknown")

    monkeypatch.setattr(market_data, "_fresh_search_from_cache", _uncached)
    monkeypatch.setattr(market_data, "resolve_provider_chain", _resolve)
    monkeypatch.setattr(market_data, "execute_provider_call", _unknown)
    outcomes: list[dict] = []

    results = await market_data.search_provider_instruments_async(
        async_db, "XLB", source_outcomes=outcomes
    )

    assert results == []
    assert outcomes == [
        {
            "provider": "massive",
            "capability": ProviderCapability.INSTRUMENT_SEARCH.value,
            "operation": "search_instruments",
            "status": "held",
            "reason_code": "provider_quota_contract_unknown",
            "error_type": "ProviderQuotaUnknownError",
        }
    ]


@pytest.mark.asyncio
async def test_single_provider_cached_search_outcome_counts_persisted_candidates(db, monkeypatch):
    async_db = AsyncSessionAdapter(db)
    massive = _resolved_provider(
        db, provider_name="massive", capability=ProviderCapability.INSTRUMENT_SEARCH
    )
    await provider_observations.store_search_snapshot(
        async_db,
        data_source_id=massive.data_source.id,
        query="oih",
        results=[
            ProviderSearchResult(
                symbol="OIH",
                name="VanEck Oil Services ETF",
                exchange="ARCX",
                instrument_type="ETF",
                raw_payload={"ticker": "OIH"},
            ),
            ProviderSearchResult(
                symbol="OIH-W",
                name="VanEck Oil Services ETF Warrant",
                exchange="ARCX",
                instrument_type="WARRANT",
                raw_payload={"ticker": "OIH-W"},
            ),
        ],
    )

    async def _one_provider(*args, **kwargs):
        return [massive]

    async def _unexpected_fetch(*args, **kwargs):
        pytest.fail("a fresh persisted search snapshot must not trigger another provider call")

    monkeypatch.setattr(market_data, "resolve_provider_chain", _one_provider)
    monkeypatch.setattr(market_data, "execute_provider_call", _unexpected_fetch)

    source_outcomes: list[dict] = []
    candidates = await market_data.search_provider_instruments_async(
        async_db, "oih", source_outcomes=source_outcomes
    )

    assert [candidate["symbol"] for candidate in candidates] == ["OIH", "OIH-W"]
    assert source_outcomes == [
        {
            "provider": "massive",
            "capability": ProviderCapability.INSTRUMENT_SEARCH.value,
            "operation": "search_instruments",
            "status": "cache_hit",
            "reason_code": "fresh_search_snapshot",
            "result_count": 2,
        }
    ]


@pytest.mark.asyncio
async def test_cached_exact_search_keeps_provider_qualified_candidates_but_merges_fuzzy_rows(
    db, monkeypatch
):
    async_db = AsyncSessionAdapter(db)
    edgar = _resolved_provider(
        db, provider_name="edgar", capability=ProviderCapability.INSTRUMENT_SEARCH
    )
    massive = _resolved_provider(
        db, provider_name="massive", capability=ProviderCapability.INSTRUMENT_SEARCH
    )
    for resolved, exchange in ((edgar, "XNYS"), (massive, "ARCX")):
        await provider_observations.store_search_snapshot(
            async_db,
            data_source_id=resolved.data_source.id,
            query="SPY",
            results=[
                ProviderSearchResult(
                    symbol="SPY",
                    name="SPDR S&P 500 ETF Trust",
                    exchange=exchange,
                    instrument_type="ETF",
                ),
                ProviderSearchResult(
                    symbol="SPY-A",
                    name="Fuzzy duplicate",
                    exchange=exchange,
                    instrument_type="ETF",
                ),
            ],
        )

    async def _two_provider_chain(*_args, **_kwargs):
        return [edgar, massive]

    async def _unexpected_fetch(*_args, **_kwargs):
        pytest.fail("fresh exact-symbol snapshots must remain cache-only")

    monkeypatch.setattr(market_data, "resolve_provider_chain", _two_provider_chain)
    monkeypatch.setattr(market_data, "execute_provider_call", _unexpected_fetch)

    rows = await market_data.search_provider_instruments_async(async_db, "SPY")

    assert [
        (row["symbol"], row["provider"], row["exchange"]) for row in rows if row["symbol"] == "SPY"
    ] == [("SPY", "edgar", "XNYS"), ("SPY", "massive", "ARCX")]
    assert sum(row["symbol"] == "SPY-A" for row in rows) == 1


@pytest.mark.asyncio
async def test_profile_fetch_persists_snapshot_and_then_reuses_cache(db, instrument, monkeypatch):
    async_db = AsyncSessionAdapter(db)
    resolved = _resolved_provider(
        db, provider_name="yfinance", capability=ProviderCapability.INSTRUMENT_METADATA
    )
    execute_calls = 0

    async def _fake_resolve(*args, **kwargs):
        return [resolved]

    async def _fake_execute(*args, **kwargs):
        nonlocal execute_calls
        execute_calls += 1
        return ProviderExecutionResult(
            provider_name="yfinance",
            data_source=resolved.data_source,
            policy=resolved.policy,
            health=resolved.health,
            result=InstrumentProfile(
                provider="yfinance",
                symbol="AAPL",
                canonical_symbol="AAPL",
                name="Apple Updated",
                description="Updated profile",
                currency="USD",
                quote_type="EQUITY",
                exchange="NASDAQ",
                raw_payload={"longName": "Apple Updated", "currency": "USD", "quoteType": "EQUITY"},
            ),
        )

    monkeypatch.setattr(market_data, "resolve_provider_chain", _fake_resolve)
    monkeypatch.setattr(market_data, "execute_provider_call", _fake_execute)

    first = await market_data.get_provider_profile_async(
        async_db, "AAPL", instrument_id=instrument.id
    )
    second = await market_data.get_provider_profile_async(
        async_db, "AAPL", instrument_id=instrument.id
    )

    instrument_row = db.execute(
        select(Instrument).where(Instrument.id == instrument.id)
    ).scalar_one()
    snapshots = db.execute(select(InstrumentProfileSnapshot)).scalars().all()
    assert execute_calls == 1
    assert first is not None and second is not None
    assert first.name == "Apple Updated"
    assert second.name == "Apple Updated"
    assert instrument_row.name == "Apple Updated"
    assert len(snapshots) == 1


@pytest.mark.asyncio
async def test_profile_fetch_without_existing_instrument_persists_by_creating_one(db, monkeypatch):
    async_db = AsyncSessionAdapter(db)
    resolved = _resolved_provider(
        db, provider_name="yfinance", capability=ProviderCapability.INSTRUMENT_METADATA
    )

    async def _fake_resolve(*args, **kwargs):
        return [resolved]

    async def _fake_execute(*args, **kwargs):
        return ProviderExecutionResult(
            provider_name="yfinance",
            data_source=resolved.data_source,
            policy=resolved.policy,
            health=resolved.health,
            result=InstrumentProfile(
                provider="yfinance",
                symbol="TSLA",
                canonical_symbol="TSLA",
                name="Tesla",
                description="Tesla profile",
                currency="USD",
                quote_type="EQUITY",
                exchange="NASDAQ",
                raw_payload={"longName": "Tesla", "currency": "USD", "quoteType": "EQUITY"},
            ),
        )

    monkeypatch.setattr(market_data, "resolve_provider_chain", _fake_resolve)
    monkeypatch.setattr(market_data, "execute_provider_call", _fake_execute)

    profile = await market_data.get_provider_profile_async(async_db, "TSLA")

    instrument_row = db.execute(select(Instrument).where(Instrument.symbol == "TSLA")).scalar_one()
    snapshots = db.execute(select(InstrumentProfileSnapshot)).scalars().all()
    assert profile is not None
    assert instrument_row.name == "Tesla"
    assert len(snapshots) == 1


@pytest.mark.asyncio
async def test_profile_fetch_can_preserve_typed_errors_for_selected_acquire(db, monkeypatch):
    async_db = AsyncSessionAdapter(db)
    error = ProviderQuotaAdmissionError("native window is full")

    async def _no_cached_profile(*_args, **_kwargs):
        return None

    async def _denied(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(market_data, "_fresh_profile_from_cache", _no_cached_profile)
    monkeypatch.setattr(market_data, "execute_provider_call", _denied)

    assert (
        await market_data.get_provider_profile_async(
            async_db, "QXHOLD", provider_name="massive", persist=False
        )
        is None
    )
    with pytest.raises(ProviderQuotaAdmissionError) as raised:
        await market_data.get_provider_profile_async(
            async_db,
            "QXHOLD",
            provider_name="massive",
            persist=False,
            raise_provider_errors=True,
        )
    assert raised.value is error


@pytest.mark.asyncio
async def test_identifier_fetch_persists_snapshot_and_identifier(db, instrument, monkeypatch):
    async_db = AsyncSessionAdapter(db)
    data_source = DataSource(name="openfigi", is_active=True)
    db.add(data_source)
    db.flush()

    async def _fake_execute(*args, **kwargs):
        return ProviderExecutionResult(
            provider_name="openfigi",
            data_source=data_source,
            policy=ProviderPolicy(
                data_source_id=data_source.id,
                capability=ProviderCapability.INSTRUMENT_IDENTIFIERS,
                base_priority=10,
                score_floor=Decimal("0"),
                score_ceiling=Decimal("100"),
                learned_weight=Decimal("0"),
                effective_score=Decimal("90"),
            ),
            health=ProviderHealthState(
                data_source_id=data_source.id,
                capability=ProviderCapability.INSTRUMENT_IDENTIFIERS,
                observed_score=Decimal("90"),
            ),
            result=[
                IdentifierRecord(
                    identifier_type="isin",
                    identifier_value="US0378331005",
                    is_primary=True,
                    source="openfigi",
                    raw_payload={"figi": "BBG000B9XRY4", "securityType": "Common Stock"},
                )
            ],
        )

    monkeypatch.setattr(instrument_mastering, "execute_provider_call", _fake_execute)

    changed = await instrument_mastering.ensure_external_identifier(async_db, instrument)

    identifier = db.execute(select(InstrumentIdentifier)).scalar_one()
    snapshot = db.execute(select(InstrumentIdentifierSnapshot)).scalar_one()
    assert changed is True
    assert identifier.identifier_value == "US0378331005"
    assert snapshot.provider_symbol == "AAPL"
    assert snapshot.payload["identifiers"][0]["raw_payload"]["securityType"] == "Common Stock"


@pytest.mark.asyncio
async def test_seed_universe_persists_discovery_snapshots(db, monkeypatch):
    async_db = AsyncSessionAdapter(db)

    class _DiscoveryProvider:
        def __init__(self, quote_types):
            self._quote_types = quote_types

        def supported_discovery_types(self):
            return list(self._quote_types)

    yfinance = _resolved_provider(
        db,
        provider_name="yfinance",
        capability=ProviderCapability.UNIVERSE_DISCOVERY,
        provider=_DiscoveryProvider(["EQUITY"]),
    )
    coingecko = _resolved_provider(
        db,
        provider_name="coingecko",
        capability=ProviderCapability.UNIVERSE_DISCOVERY,
        provider=_DiscoveryProvider(["CRYPTOCURRENCY"]),
    )

    async def _fake_resolve(*args, **kwargs):
        return [yfinance, coingecko]

    async def _fake_execute(*args, provider_name=None, operation=None, **kwargs):
        if provider_name == "yfinance":
            resolved = yfinance
            symbol = "MSFT"
            quote_type = "EQUITY"
            name = "Microsoft"
        else:
            resolved = coingecko
            symbol = "BTC-USD"
            quote_type = "CRYPTOCURRENCY"
            name = "Bitcoin"
        return ProviderExecutionResult(
            provider_name=resolved.provider_name,
            data_source=resolved.data_source,
            policy=resolved.policy,
            health=resolved.health,
            result={
                "total": 1,
                "quotes": [
                    {
                        "symbol": symbol,
                        "longName": name,
                        "currency": "USD",
                        "exchange": "NASDAQ" if quote_type == "EQUITY" else "CoinGecko",
                    }
                ],
            },
        )

    monkeypatch.setattr(instrument_sync, "resolve_provider_chain", _fake_resolve)
    monkeypatch.setattr(instrument_sync, "execute_provider_call", _fake_execute)
    monkeypatch.setattr(instrument_sync.settings, "INSTRUMENT_DISCOVERY_PAGE_DELAY_SECONDS", 0)

    result = await instrument_sync.seed_universe(async_db)

    snapshots = db.execute(select(UniverseDiscoverySnapshot)).scalars().all()
    assert result["created"] == 2
    assert (
        db.execute(select(Instrument).where(Instrument.symbol == "MSFT")).scalar_one().name
        == "Microsoft"
    )
    assert (
        db.execute(select(Instrument).where(Instrument.symbol == "BTC-USD")).scalar_one().name
        == "Bitcoin"
    )
    assert len(snapshots) == 2


@pytest.mark.asyncio
async def test_seed_universe_honors_provider_continuation_metadata(db, monkeypatch):
    """A valid continuation must not be truncated after the first discovery page."""

    async_db = AsyncSessionAdapter(db)

    class _DiscoveryProvider:
        def supported_discovery_types(self):
            return ["EQUITY"]

    massive = _resolved_provider(
        db,
        provider_name="massive",
        capability=ProviderCapability.UNIVERSE_DISCOVERY,
        provider=_DiscoveryProvider(),
    )

    pages = [
        {
            "total": 3,
            "quotes": [
                {
                    "symbol": "FIRST",
                    "longName": "First Corp",
                    "currency": "USD",
                    "exchange": "NASDAQ",
                },
                {
                    "symbol": "SECOND",
                    "longName": "Second Corp",
                    "currency": "USD",
                    "exchange": "NASDAQ",
                },
            ],
            "next_offset": 2,
        },
        {
            "total": 3,
            "quotes": [
                {
                    "symbol": "THIRD",
                    "longName": "Third Corp",
                    "currency": "USD",
                    "exchange": "NASDAQ",
                }
            ],
        },
    ]
    calls: list[int] = []

    async def _fake_resolve(*args, **kwargs):
        return [massive]

    async def _fake_execute(*args, **kwargs):
        offset = len(calls) * 2
        calls.append(offset)
        return ProviderExecutionResult(
            provider_name="massive",
            data_source=massive.data_source,
            policy=massive.policy,
            health=massive.health,
            result=pages[len(calls) - 1],
        )

    monkeypatch.setattr(instrument_sync, "resolve_provider_chain", _fake_resolve)
    monkeypatch.setattr(instrument_sync, "execute_provider_call", _fake_execute)
    monkeypatch.setattr(instrument_sync.settings, "INSTRUMENT_DISCOVERY_PAGE_DELAY_SECONDS", 0)

    result = await instrument_sync.seed_universe(async_db)

    assert result["created"] == 3
    assert calls == [0, 2]
    assert (
        db.query(Instrument).filter(Instrument.symbol.in_(["FIRST", "SECOND", "THIRD"])).count()
        == 3
    )


def _total_only_seed_setup(db, monkeypatch, page_for_offset):
    class _DiscoveryProvider:
        def supported_discovery_types(self):
            return ["EQUITY"]

    alpaca = _resolved_provider(
        db,
        provider_name="alpaca",
        capability=ProviderCapability.UNIVERSE_DISCOVERY,
        provider=_DiscoveryProvider(),
    )
    offsets: list[int] = []

    async def _fake_resolve(*args, **kwargs):
        return [alpaca]

    async def _fake_execute(db_, capability, operation, **kwargs):
        offset = int(operation.rsplit(":", 1)[1])
        offsets.append(offset)
        return ProviderExecutionResult(
            provider_name="alpaca",
            data_source=alpaca.data_source,
            policy=alpaca.policy,
            health=alpaca.health,
            result=page_for_offset(offset),
        )

    monkeypatch.setattr(instrument_sync, "resolve_provider_chain", _fake_resolve)
    monkeypatch.setattr(instrument_sync, "execute_provider_call", _fake_execute)
    monkeypatch.setattr(instrument_sync.settings, "INSTRUMENT_DISCOVERY_PAGE_DELAY_SECONDS", 0)
    return offsets


def _alpaca_quote(symbol):
    return {"symbol": symbol, "longName": f"{symbol} Corp", "currency": "USD", "exchange": "NYSE"}


@pytest.mark.asyncio
async def test_seed_universe_pages_total_only_responses_by_offset(db, monkeypatch):
    """Alpaca returns only {total, quotes}: continue at offset+len(quotes) until total."""

    universe = ["AAA", "BBB", "CCC", "DDD", "EEE"]

    def page(offset):
        return {
            "total": len(universe),
            "quotes": [_alpaca_quote(s) for s in universe[offset : offset + 2]],
        }

    offsets = _total_only_seed_setup(db, monkeypatch, page)

    result = await instrument_sync.seed_universe(AsyncSessionAdapter(db))

    assert offsets == [0, 2, 4]
    assert result["created"] == 5


@pytest.mark.asyncio
async def test_seed_universe_rejects_empty_page_before_declared_total(db, monkeypatch):
    def page(offset):
        quotes = [_alpaca_quote("AAA"), _alpaca_quote("BBB")] if offset == 0 else []
        return {"total": 5, "quotes": quotes}

    _total_only_seed_setup(db, monkeypatch, page)

    with pytest.raises(ValueError, match="empty page"):
        await instrument_sync.seed_universe(AsyncSessionAdapter(db))


@pytest.mark.asyncio
async def test_seed_universe_rejects_total_changing_during_total_only_paging(db, monkeypatch):
    def page(offset):
        return {
            "total": 4 if offset == 0 else 6,
            "quotes": [_alpaca_quote(f"S{offset}"), _alpaca_quote(f"T{offset}")],
        }

    _total_only_seed_setup(db, monkeypatch, page)

    with pytest.raises(ValueError, match="changed its declared total"):
        await instrument_sync.seed_universe(AsyncSessionAdapter(db))


@pytest.mark.asyncio
async def test_seed_universe_does_not_merge_same_ticker_across_venues(db, monkeypatch):
    """A ticker collision across known venues creates two canonical securities."""

    async_db = AsyncSessionAdapter(db)

    class _DiscoveryProvider:
        def supported_discovery_types(self):
            return ["EQUITY"]

    massive = _resolved_provider(
        db,
        provider_name="massive",
        capability=ProviderCapability.UNIVERSE_DISCOVERY,
        provider=_DiscoveryProvider(),
    )

    async def _fake_resolve(*args, **kwargs):
        return [massive]

    async def _fake_execute(*args, **kwargs):
        return ProviderExecutionResult(
            provider_name="massive",
            data_source=massive.data_source,
            policy=massive.policy,
            health=massive.health,
            result={
                "total": 2,
                "quotes": [
                    {
                        "symbol": "DUAL",
                        "longName": "Dual Nasdaq",
                        "currency": "USD",
                        "exchange": "NASDAQ",
                    },
                    {
                        "symbol": "DUAL",
                        "longName": "Dual New York",
                        "currency": "USD",
                        "exchange": "NYSE",
                    },
                ],
            },
        )

    monkeypatch.setattr(instrument_sync, "resolve_provider_chain", _fake_resolve)
    monkeypatch.setattr(instrument_sync, "execute_provider_call", _fake_execute)
    monkeypatch.setattr(instrument_sync.settings, "INSTRUMENT_DISCOVERY_PAGE_DELAY_SECONDS", 0)

    result = await instrument_sync.seed_universe(async_db)

    instruments = db.query(Instrument).filter(Instrument.symbol == "DUAL").all()
    assert result["created"] == 2
    assert len(instruments) == 2
    assert {
        db.query(Exchange).filter(Exchange.id == listing.exchange_id).one().mic
        for instrument in instruments
        for listing in instrument.listings
    } == {"XNAS", "XNYS"}


@pytest.mark.asyncio
async def test_seed_universe_reuses_stable_identifier_across_ticker_change(
    db, instrument, monkeypatch
):
    """A provider ticker change must update the stable security, not create a duplicate."""

    async_db = AsyncSessionAdapter(db)
    instrument.domain_key = "figi:BBG000B9XRY4"
    db.add(
        InstrumentIdentifier(
            instrument_id=instrument.id,
            identifier_type=InstrumentIdentifierType.FIGI,
            identifier_value="BBG000B9XRY4",
            is_primary=True,
            is_active=True,
        )
    )
    db.flush()

    class _DiscoveryProvider:
        def supported_discovery_types(self):
            return ["EQUITY"]

    massive = _resolved_provider(
        db,
        provider_name="massive",
        capability=ProviderCapability.UNIVERSE_DISCOVERY,
        provider=_DiscoveryProvider(),
    )

    async def _fake_resolve(*args, **kwargs):
        return [massive]

    async def _fake_execute(*args, **kwargs):
        return ProviderExecutionResult(
            provider_name="massive",
            data_source=massive.data_source,
            policy=massive.policy,
            health=massive.health,
            result={
                "total": 1,
                "quotes": [
                    {
                        "symbol": "NEW",
                        "longName": "Apple Inc.",
                        "currency": "USD",
                        "exchange": "NASDAQ",
                        "figi": "bbg000b9xry4",
                    }
                ],
            },
        )

    monkeypatch.setattr(instrument_sync, "resolve_provider_chain", _fake_resolve)
    monkeypatch.setattr(instrument_sync, "execute_provider_call", _fake_execute)
    monkeypatch.setattr(instrument_sync.settings, "INSTRUMENT_DISCOVERY_PAGE_DELAY_SECONDS", 0)

    result = await instrument_sync.seed_universe(async_db)

    assert result["created"] == 0
    assert result["updated"] == 1
    assert db.query(Instrument).count() == 1
    assert instrument.symbol == "AAPL"
    assert [listing.ticker for listing in instrument.listings] == ["NEW"]
    assert instrument.domain_key == "figi:BBG000B9XRY4"


@pytest.mark.asyncio
async def test_seed_universe_does_not_merge_unresolved_stable_identifier_by_ticker(
    db, instrument, monkeypatch
):
    """A new stable key is provisional and must not reuse a ticker-only legacy row."""

    async_db = AsyncSessionAdapter(db)
    db.add(
        InstrumentListing(
            instrument_id=instrument.id,
            ticker="AAPL",
            is_primary=True,
            is_active=True,
        )
    )
    db.flush()

    class _DiscoveryProvider:
        def supported_discovery_types(self):
            return ["EQUITY"]

    massive = _resolved_provider(
        db,
        provider_name="massive",
        capability=ProviderCapability.UNIVERSE_DISCOVERY,
        provider=_DiscoveryProvider(),
    )

    async def _fake_resolve(*args, **kwargs):
        return [massive]

    async def _fake_execute(*args, **kwargs):
        return ProviderExecutionResult(
            provider_name="massive",
            data_source=massive.data_source,
            policy=massive.policy,
            health=massive.health,
            result={
                "total": 1,
                "quotes": [
                    {
                        "symbol": "AAPL",
                        "longName": "Apple Inc.",
                        "currency": "USD",
                        "exchange": "NASDAQ",
                        "figi": "BBG000B9XRY4",
                    }
                ],
            },
        )

    monkeypatch.setattr(instrument_sync, "resolve_provider_chain", _fake_resolve)
    monkeypatch.setattr(instrument_sync, "execute_provider_call", _fake_execute)
    monkeypatch.setattr(instrument_sync.settings, "INSTRUMENT_DISCOVERY_PAGE_DELAY_SECONDS", 0)

    result = await instrument_sync.seed_universe(async_db)

    assert result["created"] == 1
    assert db.query(Instrument).count() == 2
    assert (
        db.query(Instrument).filter(Instrument.domain_key == "figi:BBG000B9XRY4").one().id
        != instrument.id
    )


@pytest.mark.asyncio
async def test_seed_universe_quarantines_conflicting_stable_identifier_owners(
    db, instrument, instrument_b, monkeypatch
):
    """Conflicting FIGI/ISIN owners must not be resolved by provider row order."""

    async_db = AsyncSessionAdapter(db)
    db.add_all(
        [
            InstrumentIdentifier(
                instrument_id=instrument.id,
                identifier_type=InstrumentIdentifierType.FIGI,
                identifier_value="BBG000B9XRY4",
                is_primary=True,
                is_active=True,
            ),
            InstrumentIdentifier(
                instrument_id=instrument_b.id,
                identifier_type=InstrumentIdentifierType.ISIN,
                identifier_value="US0378331005",
                is_primary=True,
                is_active=True,
            ),
        ]
    )
    db.flush()

    class _DiscoveryProvider:
        def supported_discovery_types(self):
            return ["EQUITY"]

    massive = _resolved_provider(
        db,
        provider_name="massive",
        capability=ProviderCapability.UNIVERSE_DISCOVERY,
        provider=_DiscoveryProvider(),
    )

    async def _fake_resolve(*args, **kwargs):
        return [massive]

    async def _fake_execute(*args, **kwargs):
        return ProviderExecutionResult(
            provider_name="massive",
            data_source=massive.data_source,
            policy=massive.policy,
            health=massive.health,
            result={
                "total": 1,
                "quotes": [
                    {
                        "symbol": "AAPL",
                        "longName": "Apple Inc.",
                        "currency": "USD",
                        "exchange": "NASDAQ",
                        "figi": "BBG000B9XRY4",
                        "isin": "US0378331005",
                    }
                ],
            },
        )

    monkeypatch.setattr(instrument_sync, "resolve_provider_chain", _fake_resolve)
    monkeypatch.setattr(instrument_sync, "execute_provider_call", _fake_execute)
    monkeypatch.setattr(instrument_sync.settings, "INSTRUMENT_DISCOVERY_PAGE_DELAY_SECONDS", 0)

    result = await instrument_sync.seed_universe(async_db)

    assert result == {"created": 0, "updated": 0, "total": 0}
    assert db.query(InstrumentListing).count() == 0


@pytest.mark.asyncio
async def test_seed_universe_does_not_reactivate_existing_canonical_instrument(
    db, instrument, monkeypatch
):
    """A provider lifecycle observation must not overwrite canonical active state."""

    async_db = AsyncSessionAdapter(db)
    instrument.is_active = False
    existing_listing = InstrumentListing(
        instrument_id=instrument.id,
        ticker="AAPL",
        is_primary=True,
        is_active=False,
    )
    db.add(existing_listing)
    db.flush()

    class _DiscoveryProvider:
        def supported_discovery_types(self):
            return ["EQUITY"]

    alpha = _resolved_provider(
        db,
        provider_name="alpha_vantage",
        capability=ProviderCapability.UNIVERSE_DISCOVERY,
        provider=_DiscoveryProvider(),
    )

    async def _fake_resolve(*args, **kwargs):
        return [alpha]

    async def _fake_execute(*args, **kwargs):
        return ProviderExecutionResult(
            provider_name="alpha_vantage",
            data_source=alpha.data_source,
            policy=alpha.policy,
            health=alpha.health,
            result={
                "total": 1,
                "quotes": [
                    {
                        "symbol": "AAPL",
                        "longName": "Apple Inc.",
                        "currency": "USD",
                        "exchange": "NASDAQ",
                        "status": "delisted",
                        "ipo_date": "1980-12-12",
                        "delisting_date": "2026-07-31",
                    }
                ],
            },
        )

    monkeypatch.setattr(instrument_sync, "resolve_provider_chain", _fake_resolve)
    monkeypatch.setattr(instrument_sync, "execute_provider_call", _fake_execute)
    monkeypatch.setattr(instrument_sync.settings, "INSTRUMENT_DISCOVERY_PAGE_DELAY_SECONDS", 0)

    result = await instrument_sync.seed_universe(async_db)

    assert result["updated"] == 1
    assert (
        db.execute(select(Instrument).where(Instrument.symbol == "AAPL")).scalar_one().is_active
        is False
    )
    assert (
        db.execute(
            select(InstrumentListing).where(InstrumentListing.instrument_id == instrument.id)
        )
        .scalar_one()
        .is_active
        is False
    )


@pytest.mark.asyncio
async def test_seed_universe_does_not_promote_ambiguous_sec_ticker(db, monkeypatch):
    async_db = AsyncSessionAdapter(db)

    class _DiscoveryProvider:
        def supported_discovery_types(self):
            return ["EQUITY"]

    edgar = _resolved_provider(
        db,
        provider_name="edgar",
        capability=ProviderCapability.UNIVERSE_DISCOVERY,
        provider=_DiscoveryProvider(),
    )

    async def _fake_resolve(*args, **kwargs):
        return [edgar]

    async def _fake_execute(*args, **kwargs):
        return ProviderExecutionResult(
            provider_name="edgar",
            data_source=edgar.data_source,
            policy=edgar.policy,
            health=edgar.health,
            result={
                "total": 1,
                "quotes": [
                    {
                        "symbol": "DUP",
                        "longName": "Ambiguous Issuer",
                        "currency": "USD",
                        "exchange": "NYSE",
                        "sec_cik": 1,
                        "identity_ambiguity": [
                            {"cik": 1, "name": "One Holdings", "exchange": "NYSE"},
                            {"cik": 2, "name": "Two Holdings", "exchange": "OTC"},
                        ],
                    }
                ],
            },
        )

    monkeypatch.setattr(instrument_sync, "resolve_provider_chain", _fake_resolve)
    monkeypatch.setattr(instrument_sync, "execute_provider_call", _fake_execute)
    monkeypatch.setattr(instrument_sync.settings, "INSTRUMENT_DISCOVERY_PAGE_DELAY_SECONDS", 0)

    result = await instrument_sync.seed_universe(async_db)

    assert result["created"] == 0
    assert (
        db.execute(select(Instrument).where(Instrument.symbol == "DUP")).scalar_one_or_none()
        is None
    )
    snapshot = db.execute(select(UniverseDiscoverySnapshot)).scalar_one()
    assert snapshot.payload["page"]["quotes"][0]["identity_ambiguity"]


@pytest.mark.asyncio
async def test_ingest_provider_profile_does_not_invent_mic_from_long_exchange_label(db):
    async_db = AsyncSessionAdapter(db)

    profile = InstrumentProfile(
        provider="openfigi",
        symbol="2330",
        canonical_symbol="2330",
        name="Taiwan Semiconductor Manufacturing Co Ltd",
        quote_type="EQUITY",
        exchange="TT (TAIWAN STOCK EXCHANGE)",
        identifiers=[
            IdentifierRecord(
                identifier_type="FIGI",
                identifier_value="BBG000BD8ZK0",
                source="openfigi",
            )
        ],
    )

    instrument = await instrument_mastering.ingest_provider_profile(async_db, profile)

    detail = db.execute(
        select(EquityDetail).where(EquityDetail.instrument_id == instrument.id)
    ).scalar_one()
    assert detail.exchange_mic is None
    assert instrument.currency is None
