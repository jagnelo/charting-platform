"""ETF holdings crons against a real async PostgreSQL session.

Production (2026-11-29): ``scheduled_etf_holdings_classification_refresh`` and
``scheduled_etf_holdings_refresh`` died with ``sqlalchemy.exc.MissingGreenlet``.
The in-memory unit fakes drive a sync Session, so they cannot observe lazy
loads outside the greenlet; these tests use the real asyncpg driver.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.etf_holdings import (
    ETFHolding,
    ETFHoldingsAdapterState,
    ETFHoldingsSnapshot,
    ETFProfile,
)
from app.models.instrument import Instrument
from app.services import etf_holdings_refresh
from app.services.etf_holdings import ensure_etf_profile, ensure_lightweight_etf_instrument
from app.services.instrument_mastering import ensure_instrument_type

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _async_database_url(raw_url: str) -> str:
    return raw_url.replace("postgresql://", "postgresql+asyncpg://", 1).replace(
        "postgresql+psycopg2://", "postgresql+asyncpg://", 1
    )


@pytest_asyncio.fixture
async def sessions(request, test_database_url):
    raw_url = test_database_url or request.getfixturevalue("pg_container").get_connection_url()
    schema = f"etf_greenlet_{uuid4().hex}"
    import app.models  # noqa: F401
    from app.database import Base

    bootstrap = create_async_engine(_async_database_url(raw_url))
    scoped = None
    created = False
    try:
        async with bootstrap.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            created = True
            await connection.run_sync(
                lambda sync_connection: Base.metadata.create_all(
                    sync_connection.execution_options(schema_translate_map={None: schema})
                )
            )
        scoped = create_async_engine(
            _async_database_url(raw_url),
            connect_args={"server_settings": {"search_path": schema}},
        )
        # Mirror app.database.AsyncSessionLocal (expire_on_commit=False).
        yield async_sessionmaker(scoped, expire_on_commit=False)
    finally:
        if scoped is not None:
            await scoped.dispose()
        if created:
            async with bootstrap.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await bootstrap.dispose()


async def _seed_unclassified_snapshot(session, *, symbol: str, constituent: str) -> int:
    etf = await ensure_lightweight_etf_instrument(session, symbol=symbol, name=f"{symbol} Fund")
    profile = await ensure_etf_profile(session, etf, issuer="State Street")
    equity_type_id = await ensure_instrument_type(session, "Equity", "Stock")
    holding_instrument = Instrument(
        instrument_type_id=equity_type_id,
        symbol=constituent,
        name=f"{constituent} Inc",
        currency="USD",
        is_active=True,
    )
    session.add(holding_instrument)
    await session.flush()
    snapshot = ETFHoldingsSnapshot(
        etf_profile_id=profile.id,
        composition_date=date(2026, 11, 27),
        known_at=datetime(2026, 11, 28, tzinfo=UTC),
        provenance="issuer_current_holdings",
        source_provider="spdr",
        snapshot_hash=uuid4().hex,
        row_count=1,
        resolved_count=1,
    )
    session.add(snapshot)
    await session.flush()
    session.add(
        ETFHolding(
            snapshot_id=snapshot.id,
            constituent_instrument_id=holding_instrument.id,
            position=1,
            reported_symbol=constituent,
            reported_name=f"{constituent} Inc",
            weight=Decimal("0.5"),
            holding_type="equity",
            row_type="security",
            source_row_hash=uuid4().hex,
            is_resolved=True,
        )
    )
    await session.flush()
    return profile.id


async def test_classification_reconcile_counts_rows_after_snapshot_refresh(sessions, monkeypatch):
    """The post-reconcile row counts must not lazy-load on the async session.

    ``reconcile_snapshot_constituents`` ends with ``db.refresh(snapshot)``,
    which expires ``snapshot.rows``; reading it afterwards used to raise
    MissingGreenlet in ``reconcile_all_etf_holdings_classifications``.
    """

    async def fake_resolve(db, row, *, source_provider, allow_provider_enrichment=True):
        instrument = (
            await db.execute(select(Instrument).where(Instrument.symbol == row.symbol))
        ).scalar_one()
        return instrument, Decimal("1.0"), "resolved by test"

    monkeypatch.setattr("app.services.etf_holdings._resolve_or_create_constituent", fake_resolve)

    async with sessions() as session:
        await _seed_unclassified_snapshot(session, symbol="XLK", constituent="GREENLETCO")
        await session.commit()

    async with sessions() as session:
        summary = await etf_holdings_refresh.reconcile_all_etf_holdings_classifications(
            session, max_profiles=5, max_enrichments_per_profile=5
        )
        await session.commit()

    assert summary["failed"] == 0
    assert summary["processed"] == 1
    assert summary["remaining"] == 1  # constituent still has no sector/industry


async def test_refresh_all_survives_a_failing_profile_before_a_healthy_one(sessions, monkeypatch):
    """A failed ETF (savepoint rollback / session churn) must not poison the loop."""

    async with sessions() as session:
        first = await _seed_unclassified_snapshot(session, symbol="XLK", constituent="AAAA")
        second = await _seed_unclassified_snapshot(session, symbol="XLF", constituent="BBBB")
        for profile_id in (first, second):
            profile = await session.get(ETFProfile, profile_id)
            profile.adapter_key = "spdr"
        await session.commit()

    calls: list[str] = []

    async def fake_refresh(db, profile, **kwargs):
        calls.append(profile.instrument.symbol)
        if profile.instrument.symbol == "XLK":
            async with etf_holdings_refresh._bootstrap_savepoint(db):
                profile.adapter_status = "mutated-then-rolled-back"
                await db.flush()
                raise RuntimeError("issuer fetch exploded")
        return None

    monkeypatch.setattr(etf_holdings_refresh, "_refresh_adapter_route", fake_refresh)

    async with sessions() as session:
        summary = await etf_holdings_refresh.refresh_all_known_etf_holdings(session)
        await session.commit()

    assert calls == ["XLK", "XLF"]
    assert summary["failed"] == 1
    assert summary["refreshed"] == 1
    async with sessions() as session:
        states = (await session.execute(select(ETFHoldingsAdapterState))).scalars().all()
        assert {state.status for state in states} == {"failure", "success"}
