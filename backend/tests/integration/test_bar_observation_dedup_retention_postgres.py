"""Bar-observation write dedup and retention against real PostgreSQL.

Production (2026-12-02): market_bar_observation held ~7.4 rows per bar key, all
re-observations of identical OHLCV, because observed_at is in the unique key.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
TS = datetime(2026, 11, 2, tzinfo=UTC)


def _async_database_url(raw_url: str) -> str:
    return raw_url.replace("postgresql://", "postgresql+asyncpg://", 1).replace(
        "postgresql+psycopg2://", "postgresql+asyncpg://", 1
    )


@pytest_asyncio.fixture
async def obs_sessions(request, test_database_url):
    raw_url = test_database_url
    if not raw_url:
        raw_url = request.getfixturevalue("pg_container").get_connection_url()
    schema = f"bar_obs_retention_{uuid4().hex}"
    import app.models  # noqa: F401
    from app.database import Base

    bootstrap_engine = create_async_engine(_async_database_url(raw_url))
    scoped_engine = None
    created = False
    try:
        async with bootstrap_engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            created = True
            await connection.run_sync(
                lambda sync_connection: Base.metadata.create_all(
                    sync_connection.execution_options(schema_translate_map={None: schema})
                )
            )
        scoped_engine = create_async_engine(
            _async_database_url(raw_url),
            connect_args={"server_settings": {"search_path": schema}},
        )
        yield async_sessionmaker(scoped_engine, expire_on_commit=False)
    finally:
        if scoped_engine is not None:
            await scoped_engine.dispose()
        if created:
            async with bootstrap_engine.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await bootstrap_engine.dispose()


async def _no_fk(db):
    # Instrument/data_source rows are irrelevant to this behaviour.
    await db.execute(text("SET session_replication_role = replica"))


def _obs(day_offset, close="101", *, ts=TS, instrument_id=1, scope="legacy:regular", **extra):
    from app.models.ohlcv import Timeframe
    from app.models.provider_observation import MarketBarObservation

    values = dict(
        instrument_id=instrument_id,
        data_source_id=1,
        timeframe=Timeframe.D1,
        ts=ts,
        scope_key=scope,
        observed_at=NOW - timedelta(days=day_offset),
        open=Decimal("100"),
        high=Decimal("102"),
        low=Decimal("99"),
        close=Decimal(close),
        volume=Decimal("1000"),
        vwap=None,
        is_adjusted=True,
        adjustment_basis="raw",
        adjustment_version="legacy",
    )
    values.update(extra)
    return MarketBarObservation(**values)


async def _ages(sessions, instrument_id=1, ts=TS):
    from app.models.provider_observation import MarketBarObservation as M

    async with sessions() as db:
        rows = (
            await db.execute(
                select(M.observed_at, M.close)
                .where(
                    M.instrument_id == instrument_id, M.ts == ts, M.scope_key == "legacy:regular"
                )
                .order_by(M.observed_at)
            )
        ).all()
    return [((NOW - r.observed_at).days, str(r.close)) for r in rows]


def _bar(close="101", observed_ts=TS):
    from app.models.ohlcv import OHLCVBar, Timeframe

    return OHLCVBar(
        instrument_id=1,
        data_source_id=1,
        timeframe=Timeframe.D1,
        ts=observed_ts,
        session="regular",
        open=100,
        high=102,
        low=99,
        close=float(close),
        volume=1000,
        is_adjusted=True,
        adjustment_basis="raw",
        adjustment_version="legacy",
    )


async def test_writer_skips_identical_and_records_revisions(obs_sessions):
    from app.models.provider_observation import MarketBarObservation as M
    from app.services.market_data import _record_bar_observations

    async def record(bars, day):
        async with obs_sessions() as db:
            await _no_fk(db)
            await _record_bar_observations(
                db,
                bars,
                data_source_id=1,
                provider_symbol="X",
                observed_at=NOW - timedelta(days=day),
            )
            await db.commit()

    await record([_bar("101")], 5)
    await record([_bar("101")], 4)  # identical (float vs Numeric(20,8) round trip)
    await record([_bar("101"), _bar("101", TS + timedelta(days=1))], 3)  # only the new ts is new
    await record([_bar("103")], 2)  # provider revision
    await record([_bar("101")], 1)  # revision back to an earlier value is a change

    assert await _ages(obs_sessions) == [
        (5, "101.00000000"),
        (2, "103.00000000"),
        (1, "101.00000000"),
    ]
    async with obs_sessions() as db:
        count = (await db.execute(select(text("count(*)")).select_from(M))).scalar_one()
    assert count == 4


async def test_prune_keeps_first_latest_revisions_and_young_rows(obs_sessions):
    from app.services.market_bar_observation_retention import prune_redundant_bar_observations

    async with obs_sessions() as db:
        await _no_fk(db)
        db.add_all(
            [
                # key A: identical run 30,29,28,27 then revision 26 (identical 25), latest 24
                _obs(30),
                _obs(29),
                _obs(28),
                _obs(27),
                _obs(26, "105"),
                _obs(25, "105"),
                _obs(24, "105"),
                # key B: one row only
                _obs(40, ts=TS + timedelta(days=1)),
                # key C: identical rows but all younger than the cutoff
                _obs(3, ts=TS + timedelta(days=2)),
                _obs(2, ts=TS + timedelta(days=2)),
                _obs(1, ts=TS + timedelta(days=2)),
                # key D: other scope with a null-vs-null volume run
                _obs(20, scope="series:9:regular", volume=None),
                _obs(19, scope="series:9:regular", volume=None),
                _obs(18, scope="series:9:regular", volume=None),
            ]
        )
        await db.commit()

    summary = await prune_redundant_bar_observations(
        obs_sessions, min_age_days=7, batch_size=4, max_seconds=60, now=NOW
    )

    # A: 29,28 (middle of first run; 27 deleted too: identical to 28 with a newer row)
    # and 25 (identical to 26, has newer 24). Kept: 30, 26, 24.
    assert await _ages(obs_sessions) == [
        (30, "101.00000000"),
        (26, "105.00000000"),
        (24, "105.00000000"),
    ]
    assert await _ages(obs_sessions, ts=TS + timedelta(days=1)) == [(40, "101.00000000")]
    assert len(await _ages(obs_sessions, ts=TS + timedelta(days=2))) == 3
    from app.models.provider_observation import MarketBarObservation as M

    async with obs_sessions() as db:
        scoped = (
            (await db.execute(select(M.observed_at).where(M.scope_key == "series:9:regular")))
            .scalars()
            .all()
        )
    assert len(scoped) == 2  # first and latest of the run
    assert summary["deleted"] == 4 + 1 and summary["completed_pass"] is True
    assert summary["batches"] >= 3

    again = await prune_redundant_bar_observations(
        obs_sessions, min_age_days=7, batch_size=4, max_seconds=60, now=NOW
    )
    assert again["deleted"] == 0


async def test_prune_respects_time_budget_and_resumes(obs_sessions):
    from app.services.market_bar_observation_retention import prune_redundant_bar_observations

    async with obs_sessions() as db:
        await _no_fk(db)
        db.add_all([_obs(30 - i) for i in range(8)])  # one run of 8 identical rows
        await db.commit()

    spent = await prune_redundant_bar_observations(
        obs_sessions, min_age_days=7, batch_size=2, max_seconds=0, now=NOW
    )
    assert spent["budget_exhausted"] is True and spent["deleted"] == 0
    assert len(await _ages(obs_sessions)) == 8

    first = await prune_redundant_bar_observations(
        obs_sessions, min_age_days=7, batch_size=2, max_seconds=60, now=NOW, start_after_id=0
    )
    assert first["deleted"] == 6
    assert [age for age, _ in await _ages(obs_sessions)] == [30, 23]
