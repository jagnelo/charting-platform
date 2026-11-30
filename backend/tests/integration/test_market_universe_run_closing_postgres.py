"""Universe reconciliation run closing and deadlock replay against real PostgreSQL.

Production (2026-11-25..29): the daily reconciliation raised asyncpg
DeadlockDetectedError on ``UPDATE instrument`` and, on the 3600 s arq timeout,
left four ``market_universe_reconciliation_run`` rows stuck in ``running``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.data_source import DataSource
from app.models.market_data_foundation import MarketUniverseReconciliationRun
from app.services import market_universe

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _async_database_url(raw_url: str) -> str:
    return raw_url.replace("postgresql://", "postgresql+asyncpg://", 1).replace(
        "postgresql+psycopg2://", "postgresql+asyncpg://", 1
    )


@pytest_asyncio.fixture
async def sessions(request, test_database_url):
    raw_url = test_database_url or request.getfixturevalue("pg_container").get_connection_url()
    schema = f"universe_run_close_{uuid4().hex}"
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
        yield async_sessionmaker(scoped, expire_on_commit=False)
    finally:
        if scoped is not None:
            await scoped.dispose()
        if created:
            async with bootstrap.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await bootstrap.dispose()


async def _make_source(session) -> int:
    source = DataSource(name=f"src_{uuid4().hex[:8]}", base_url="https://example.test")
    session.add(source)
    await session.commit()
    return source.id


async def _insert_run(session, source_id, *, status, age):
    when = datetime.now(UTC) - age
    run = MarketUniverseReconciliationRun(
        data_source_id=source_id, quote_type="EQUITY", observed_at=when, status=status
    )
    session.add(run)
    await session.commit()
    await session.execute(
        text("UPDATE market_universe_reconciliation_run SET updated_at = :u WHERE id = :id"),
        {"u": when, "id": run.id},
    )
    await session.commit()
    return run.id


async def _row(session, run_id):
    return (
        await session.execute(
            text(
                "SELECT status, finished_at, error FROM market_universe_reconciliation_run"
                " WHERE id = :id"
            ),
            {"id": run_id},
        )
    ).one()


async def test_reaper_closes_only_stale_running_rows_and_is_idempotent(sessions, monkeypatch):
    monkeypatch.setattr(market_universe.settings, "MARKET_UNIVERSE_RUN_STALE_AFTER_SECONDS", 14400)
    async with sessions() as session:
        source_id = await _make_source(session)
        stale = await _insert_run(session, source_id, status="running", age=timedelta(days=2))
        fresh = await _insert_run(session, source_id, status="running", age=timedelta(minutes=5))
        done = await _insert_run(session, source_id, status="complete", age=timedelta(days=2))

        assert await market_universe.reap_stale_reconciliation_runs(session) == 1
        assert await market_universe.reap_stale_reconciliation_runs(session) == 0

        status, finished_at, error = await _row(session, stale)
        assert status == "failed" and finished_at is not None
        assert error.startswith("abandoned:")
        assert (await _row(session, fresh))[0] == "running"
        assert (await _row(session, done))[0] == "complete"


async def test_cancelled_reconciliation_closes_its_run_as_cancelled(sessions, monkeypatch):
    monkeypatch.setattr(market_universe, "_run_close_session", lambda: sessions())
    started = asyncio.Event()

    async with sessions() as session:
        source_id = await _make_source(session)
        source = await session.get(DataSource, source_id)

    async def fake_chain(*_args, **_kwargs):
        return [SimpleNamespace(provider_name="alpaca", data_source=source)]

    async def hang(*_args, **_kwargs):
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(market_universe, "resolve_provider_chain", fake_chain)
    monkeypatch.setattr(
        market_universe,
        "get_discovery_provider",
        lambda _name: SimpleNamespace(supported_discovery_types=lambda: ["EQUITY"]),
    )
    monkeypatch.setattr(market_universe, "execute_provider_call", hang)

    async with sessions() as session:
        task = asyncio.create_task(market_universe.reconcile_us_universe(session))
        await asyncio.wait_for(started.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    async with sessions() as session:
        status, finished_at, error = (
            await session.execute(
                text("SELECT status, finished_at, error FROM market_universe_reconciliation_run")
            )
        ).one()
    assert status == "cancelled"
    assert finished_at is not None
    assert "CancelledError" in error


async def test_real_deadlock_between_two_batches_is_replayed(sessions, monkeypatch):
    """Opposite-order row updates deadlock in PostgreSQL; the victim batch is replayed."""

    async with sessions() as session:
        await session.execute(text("CREATE TABLE probe (id int PRIMARY KEY, v text)"))
        await session.execute(text("INSERT INTO probe VALUES (1, 'a'), (2, 'b')"))
        await session.commit()

    barrier = asyncio.Barrier(2)
    deadlocks = {"n": 0}
    orders: dict[int, list[int]] = {}
    attempted: set[int] = set()

    async def reconcile_rows(db, *, run, rows, **_kwargs):
        order = orders[run.id]
        first_attempt = run.id not in attempted
        attempted.add(run.id)
        for probe_id in order:
            await db.execute(
                text("UPDATE probe SET v = :v WHERE id = :id"),
                {"v": f"w{order[0]}", "id": probe_id},
            )
            if first_attempt and probe_id == order[0]:
                # Both sessions now hold their first row lock.
                await asyncio.wait_for(barrier.wait(), timeout=10)
        return set()

    async def no_sleep(_seconds):
        return None

    real_is_deadlock = market_universe._is_deadlock_error

    def counting_is_deadlock(exc):
        hit = real_is_deadlock(exc)
        deadlocks["n"] += int(hit)
        return hit

    monkeypatch.setattr(market_universe, "_reconcile_rows", reconcile_rows)
    monkeypatch.setattr(market_universe, "_is_deadlock_error", counting_is_deadlock)

    async def worker(order):
        async with sessions() as session:
            run = MarketUniverseReconciliationRun(
                data_source_id=await _make_source(session),
                quote_type="EQUITY",
                observed_at=datetime.now(UTC),
                status="running",
            )
            session.add(run)
            await session.commit()
            orders[run.id] = order
            keys = await market_universe._reconcile_rows_in_batches(
                session, run=run, rows=[{}], sleep=no_sleep
            )
            await session.commit()
            return keys

    results = await asyncio.gather(worker([1, 2]), worker([2, 1]))

    assert deadlocks["n"] == 1  # exactly one victim; the survivor never retried
    assert results == [set(), set()]
    async with sessions() as session:
        rows = (await session.execute(text("SELECT id, v FROM probe ORDER BY id"))).all()
    assert len({r.v for r in rows}) == 1
