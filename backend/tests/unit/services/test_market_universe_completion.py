"""Deadlock-safety, run-closing and fan-out behaviour of the universe reconciliation."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.models.data_source import DataSource
from app.models.market_data_foundation import MarketUniverseReconciliationRun
from app.services import market_universe
from app.tasks import data_tasks
from tests.unit.conftest import AsyncSessionAdapter


class DeadlockDetectedError(Exception):
    """Mirrors asyncpg.exceptions.DeadlockDetectedError by name."""


class _Wrapped(Exception):
    """Mirrors SQLAlchemy's DBAPIError wrapping the driver error in ``orig``."""

    def __init__(self, orig):
        super().__init__("wrapped")
        self.orig = orig


class _FakeDb:
    def __init__(self):
        self.commits = 0
        self.rollbacks = 0
        self.refreshed = []

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1

    async def refresh(self, obj):
        self.refreshed.append(obj)


async def _no_sleep(_seconds):
    return None


def test_deadlock_detection_sees_wrapped_driver_error_and_sqlstate():
    assert market_universe._is_deadlock_error(DeadlockDetectedError())
    assert market_universe._is_deadlock_error(_Wrapped(DeadlockDetectedError()))
    sqlstate_error = type("E", (Exception,), {"sqlstate": "40P01"})()
    assert market_universe._is_deadlock_error(sqlstate_error)
    assert not market_universe._is_deadlock_error(ValueError("boom"))
    assert not market_universe._is_deadlock_error(_Wrapped(ValueError("x")))


@pytest.mark.asyncio
async def test_rows_are_applied_in_bounded_committed_batches(monkeypatch):
    seen = []

    async def fake_rows(db, *, run, rows, **kwargs):
        seen.append([r["symbol"] for r in rows])
        return {(r["symbol"], None, "EQUITY") for r in rows}

    monkeypatch.setattr(market_universe, "_reconcile_rows", fake_rows)
    db = _FakeDb()
    rows = [{"symbol": f"S{i}"} for i in range(5)]

    keys = await market_universe._reconcile_rows_in_batches(
        db, run=object(), rows=rows, batch_size=2, sleep=_no_sleep
    )

    assert seen == [["S0", "S1"], ["S2", "S3"], ["S4"]]
    assert db.commits == 3
    assert len(keys) == 5


@pytest.mark.asyncio
async def test_deadlocked_batch_is_rolled_back_and_replayed(monkeypatch):
    attempts = {"n": 0}

    async def fake_rows(db, *, run, rows, **kwargs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise _Wrapped(DeadlockDetectedError())
        return set()

    monkeypatch.setattr(market_universe, "_reconcile_rows", fake_rows)
    db = _FakeDb()
    run = object()

    await market_universe._reconcile_rows_in_batches(
        db, run=run, rows=[{"symbol": "A"}], batch_size=10, sleep=_no_sleep
    )

    assert attempts["n"] == 2
    assert db.rollbacks == 1
    assert db.refreshed == [run]


@pytest.mark.asyncio
async def test_deadlock_retries_are_bounded_and_other_errors_not_retried(monkeypatch):
    calls = {"n": 0}

    async def always_deadlock(db, *, run, rows, **kwargs):
        calls["n"] += 1
        raise DeadlockDetectedError()

    monkeypatch.setattr(market_universe, "_reconcile_rows", always_deadlock)
    with pytest.raises(DeadlockDetectedError):
        await market_universe._reconcile_rows_in_batches(
            _FakeDb(), run=object(), rows=[{}], max_deadlock_retries=2, sleep=_no_sleep
        )
    assert calls["n"] == 3

    calls["n"] = 0

    async def other_error(db, *, run, rows, **kwargs):
        calls["n"] += 1
        raise ValueError("not a deadlock")

    monkeypatch.setattr(market_universe, "_reconcile_rows", other_error)
    with pytest.raises(ValueError):
        await market_universe._reconcile_rows_in_batches(
            _FakeDb(), run=object(), rows=[{}], max_deadlock_retries=2, sleep=_no_sleep
        )
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_reap_closes_only_stale_running_runs(db):
    source = DataSource(name="reap_src", base_url="https://reap.example.test")
    db.add(source)
    db.flush()
    now = datetime.now(UTC)

    def run(status, age_hours):
        row = MarketUniverseReconciliationRun(
            data_source_id=source.id,
            quote_type="EQUITY",
            observed_at=now - timedelta(hours=age_hours),
            status=status,
        )
        db.add(row)
        db.flush()
        db.execute(
            MarketUniverseReconciliationRun.__table__.update()
            .where(MarketUniverseReconciliationRun.id == row.id)
            .values(updated_at=now - timedelta(hours=age_hours))
        )
        return row

    stale, fresh, done = run("running", 30), run("running", 1), run("complete", 30)
    db.commit()

    reaped = await market_universe.reap_stale_reconciliation_runs(AsyncSessionAdapter(db), now=now)
    db.expire_all()

    assert reaped == 1
    assert stale.status == "failed" and stale.finished_at is not None
    assert stale.error.startswith("abandoned:")
    assert fresh.status == "running"
    assert done.status == "complete"


@pytest.mark.asyncio
async def test_plan_units_groups_nms_providers_and_isolates_others(monkeypatch):
    names = ["alpaca", "cta_plan", "edgar", "nasdaq", "finra_otc_directory", "binance"]

    async def fake_chain(*_a, **_k):
        return [SimpleNamespace(provider_name=n) for n in names]

    monkeypatch.setattr(market_universe, "resolve_provider_chain", fake_chain)

    units = await market_universe.plan_reconciliation_units(object())

    assert units == [
        ["alpaca"],
        ["cta_plan", "nasdaq"],
        ["edgar"],
        ["finra_otc_directory"],
        ["binance"],
    ]


class _FakeRedis:
    def __init__(self, duplicates=()):
        self.jobs = []
        self.duplicates = set(duplicates)

    async def enqueue_job(self, name, *args, _job_id=None, _expires=None, **kw):
        self.jobs.append((name, args, _job_id, _expires))
        return None if _job_id in self.duplicates else object()


class _Session:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *exc):
        return False


PLAN = [["alpaca"], ["cta_plan", "nasdaq"], ["edgar"]]


@pytest.mark.asyncio
async def test_cron_enqueues_only_the_first_unit_with_day_scoped_id(monkeypatch):
    async def fake_plan(_db):
        return PLAN

    monkeypatch.setattr(data_tasks, "AsyncSessionLocal", lambda: _Session())
    monkeypatch.setattr(data_tasks, "plan_reconciliation_units", fake_plan)
    day = datetime.now(UTC).date().isoformat()
    redis = _FakeRedis()

    result = await data_tasks.reconcile_market_universe({"redis": redis})

    unit_jobs = [j for j in redis.jobs if j[0] == data_tasks.UNIVERSE_UNIT_JOB]
    assert len(unit_jobs) == 1
    assert unit_jobs[0][1] == (PLAN, 0, day)
    assert unit_jobs[0][2] == f"market-universe-reconcile:{day}:0:alpaca"
    assert result["first_unit_queued"] is True
    assert any(j[0] == data_tasks.UNIVERSE_COVERAGE_JOB for j in redis.jobs)


@pytest.mark.asyncio
async def test_repeat_cron_tick_is_deduplicated_by_job_id(monkeypatch):
    async def fake_plan(_db):
        return PLAN

    monkeypatch.setattr(data_tasks, "AsyncSessionLocal", lambda: _Session())
    monkeypatch.setattr(data_tasks, "plan_reconciliation_units", fake_plan)
    day = datetime.now(UTC).date().isoformat()
    redis = _FakeRedis(duplicates={f"market-universe-reconcile:{day}:0:alpaca"})

    result = await data_tasks.reconcile_market_universe({"redis": redis})

    assert result["first_unit_queued"] is False


async def _run_unit(monkeypatch, index, outcome):
    async def fake_run(unit):
        if outcome == "raise":
            raise RuntimeError("boom")
        if outcome == "cancel":
            raise asyncio.CancelledError()
        return {"status": "complete", "providers": unit}

    monkeypatch.setattr(data_tasks, "_run_universe_unit", fake_run)
    redis = _FakeRedis()
    ctx = {"redis": redis}
    call = data_tasks.reconcile_market_universe_unit(ctx, PLAN, index, "2026-11-30")
    return redis, call


@pytest.mark.asyncio
async def test_unit_enqueues_next_unit_on_success(monkeypatch):
    redis, call = await _run_unit(monkeypatch, 0, "ok")
    assert (await call)["status"] == "complete"
    assert [(j[1], j[2]) for j in redis.jobs] == [
        ((PLAN, 1, "2026-11-30"), "market-universe-reconcile:2026-11-30:1:cta_plan+nasdaq")
    ]


@pytest.mark.asyncio
async def test_unit_enqueues_next_unit_when_it_raises_and_still_raises(monkeypatch):
    redis, call = await _run_unit(monkeypatch, 1, "raise")
    with pytest.raises(RuntimeError):
        await call
    assert [j[2] for j in redis.jobs] == ["market-universe-reconcile:2026-11-30:2:edgar"]


@pytest.mark.asyncio
async def test_unit_enqueues_next_unit_when_cancelled_and_propagates_cancel(monkeypatch):
    redis, call = await _run_unit(monkeypatch, 0, "cancel")
    with pytest.raises(asyncio.CancelledError):
        await call
    assert len(redis.jobs) == 1 and redis.jobs[0][1][1] == 1


@pytest.mark.asyncio
async def test_last_unit_enqueues_nothing(monkeypatch):
    redis, call = await _run_unit(monkeypatch, 2, "ok")
    await call
    assert redis.jobs == []


@pytest.mark.asyncio
async def test_failed_enqueue_does_not_mask_the_unit_result(monkeypatch):
    async def fake_run(unit):
        return {"status": "complete"}

    class _BrokenRedis:
        async def enqueue_job(self, *a, **k):
            raise ConnectionError("redis down")

    monkeypatch.setattr(data_tasks, "_run_universe_unit", fake_run)
    result = await data_tasks.reconcile_market_universe_unit(
        {"redis": _BrokenRedis()}, PLAN, 0, "2026-11-30"
    )
    assert result == {"status": "complete"}


@pytest.mark.asyncio
async def test_inline_fallback_isolates_a_failing_unit(monkeypatch):
    async def fake_plan(_db):
        return [["alpaca"], ["edgar"], ["nasdaq"]]

    ran = []

    async def fake_reconcile(_db, *, provider_names):
        ran.append(provider_names)
        if provider_names == ["edgar"]:
            raise DeadlockDetectedError("deadlock")
        return {"status": "complete", "providers": provider_names, "runs": []}

    async def fake_cov():
        return {"eligible_instruments": 0}

    monkeypatch.setattr(data_tasks, "AsyncSessionLocal", lambda: _Session())
    monkeypatch.setattr(data_tasks, "plan_reconciliation_units", fake_plan)
    monkeypatch.setattr(data_tasks, "reconcile_us_universe", fake_reconcile)
    monkeypatch.setattr(data_tasks, "_run_core_daily_coverage", fake_cov)

    result = await data_tasks.reconcile_market_universe({})

    assert ran == [["alpaca"], ["edgar"], ["nasdaq"]]
    assert [u["status"] for u in result["units"]] == ["complete", "failed", "complete"]


def test_unit_job_is_registered_with_its_own_timeout():
    from app.workers import arq_worker

    registered = {
        getattr(f, "name", None): f
        for f in arq_worker.WorkerSettings.functions
        if hasattr(f, "timeout_s")
    }
    unit = registered[data_tasks.UNIVERSE_UNIT_JOB]
    assert unit.timeout_s == arq_worker.UNIVERSE_RECONCILIATION_UNIT_TIMEOUT_SECONDS
    assert unit.timeout_s > arq_worker.WorkerSettings.job_timeout
    assert data_tasks.UNIVERSE_COVERAGE_JOB in registered
