import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.models.ohlcv import Timeframe
from app.tasks import data_tasks
from app.workers import arq_worker


class _AsyncNested:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False


class _RefreshRunSession:
    def __init__(self, run):
        self.run = run
        self.commits = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def get(self, _model, _run_id):
        return self.run

    def begin_nested(self):
        return _AsyncNested()

    async def commit(self):
        self.commits += 1


class _RefreshQueueSession:
    def __init__(self):
        self.commits = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def get(self, _model, _instrument_id):
        return SimpleNamespace(id=_instrument_id, symbol="AAPL")

    async def commit(self):
        self.commits += 1


def test_arq_worker_uses_bounded_redis_connect_timeout_and_keeps_retry_defaults():
    settings = arq_worker.WorkerSettings.redis_settings

    assert settings.conn_timeout == 5
    assert settings.conn_retries == 5
    assert settings.conn_retry_delay == 1


def test_refresh_queue_batch_limit_uses_configured_bound(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_DATA_REFRESH_QUEUE_BATCH_SIZE", 240)

    assert data_tasks._refresh_queue_batch_limit() == 240
    assert data_tasks._refresh_queue_batch_limit(0) == 1
    assert data_tasks._refresh_queue_batch_limit(900) == 500


def test_refresh_queue_batch_limit_falls_back_for_invalid_configuration(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_DATA_REFRESH_QUEUE_BATCH_SIZE", "invalid")

    assert data_tasks._refresh_queue_batch_limit() == 100


@pytest.mark.asyncio
async def test_daily_history_refresh_is_explicitly_disabled_by_default(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_DATA_REFRESH_SCHEDULE_ENABLED", False)

    result = await arq_worker.scheduled_daily_history_refresh({})

    assert result == {"skipped": True, "reason": "schedule disabled"}


@pytest.mark.asyncio
async def test_daily_history_refresh_delegates_to_canonical_batch_task(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_DATA_REFRESH_SCHEDULE_ENABLED", True)
    calls = []

    deadlines = []

    async def fake_enqueue(ctx, *, deadline):
        calls.append(ctx)
        deadlines.append(deadline)
        return {"queued": 3, "mode": "enqueue_only"}

    monkeypatch.setattr(data_tasks, "enqueue_core_refresh_jobs", fake_enqueue)

    result = await arq_worker.scheduled_daily_history_refresh({"redis": "test"})

    assert result == {"queued": 3, "mode": "enqueue_only"}
    assert calls == [{"redis": "test"}]
    # The whole-universe pass is bounded so it cannot run into the job timeout.
    assert len(deadlines) == 1 and deadlines[0] is not None


@pytest.mark.asyncio
async def test_refresh_queue_process_delegates_to_bounded_worker_task(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_DATA_REFRESH_SCHEDULE_ENABLED", True)
    calls = []

    deadlines = []

    async def fake_enqueue(ctx, *, deadline):
        calls.append(("enqueue", ctx))
        deadlines.append(deadline)
        return {"queued": 2}

    async def fake_process(ctx, *, deadline):
        calls.append(("process", ctx))
        deadlines.append(deadline)
        return {"claimed": 4, "completed": 3, "retried": 1}

    monkeypatch.setattr(data_tasks, "enqueue_core_refresh_jobs", fake_enqueue)
    monkeypatch.setattr(data_tasks, "process_refresh_jobs", fake_process)

    result = await arq_worker.scheduled_refresh_queue_process({"redis": "test"})

    assert result == {"claimed": 4, "completed": 3, "retried": 1}
    assert calls == [("enqueue", {"redis": "test"}), ("process", {"redis": "test"})]
    # Planning and draining share one budget so the tick ends inside the job timeout.
    assert deadlines[0] is not None and deadlines[0] == deadlines[1]


@pytest.mark.asyncio
async def test_refresh_queue_process_still_drains_when_the_planner_fails(monkeypatch, caplog):
    """Production regression: a planner error stopped every scheduled drain for 15 hours."""

    monkeypatch.setattr(settings, "MARKET_DATA_REFRESH_SCHEDULE_ENABLED", True)

    async def failing_enqueue(ctx, *, deadline):
        raise RuntimeError("planner defect")

    process = AsyncMock(return_value={"claimed": 2, "completed": 2})
    monkeypatch.setattr(data_tasks, "enqueue_core_refresh_jobs", failing_enqueue)
    monkeypatch.setattr(data_tasks, "process_refresh_jobs", process)

    with caplog.at_level("ERROR"):
        result = await arq_worker.scheduled_refresh_queue_process({"redis": "test"})

    assert result == {"claimed": 2, "completed": 2}
    process.assert_awaited_once()
    assert process.await_args.args == ({"redis": "test"},)
    assert "Refresh planner failed" in caplog.text


@pytest.mark.asyncio
async def test_refresh_queue_process_tops_up_drains_before_planning(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_DATA_REFRESH_SCHEDULE_ENABLED", True)
    order = []

    async def fake_top_up(ctx):
        order.append("top_up")
        return 3

    async def fake_enqueue(ctx, *, deadline):
        order.append("plan")
        return {"queued": 1}

    async def fake_process(ctx, *, deadline):
        order.append("process")
        return {"claimed": 1}

    monkeypatch.setattr(data_tasks, "top_up_refresh_drains", fake_top_up)
    monkeypatch.setattr(data_tasks, "enqueue_core_refresh_jobs", fake_enqueue)
    monkeypatch.setattr(data_tasks, "process_refresh_jobs", fake_process)

    result = await arq_worker.scheduled_refresh_queue_process({"redis": "test"})

    assert result == {"claimed": 1}
    assert order == ["top_up", "plan", "process"]


@pytest.mark.asyncio
async def test_refresh_queue_process_still_plans_and_drains_when_top_up_raises(monkeypatch, caplog):
    monkeypatch.setattr(settings, "MARKET_DATA_REFRESH_SCHEDULE_ENABLED", True)
    enqueue = AsyncMock(return_value={"queued": 1})
    process = AsyncMock(return_value={"claimed": 2})
    monkeypatch.setattr(
        data_tasks, "top_up_refresh_drains", AsyncMock(side_effect=RuntimeError("boom"))
    )
    monkeypatch.setattr(data_tasks, "enqueue_core_refresh_jobs", enqueue)
    monkeypatch.setattr(data_tasks, "process_refresh_jobs", process)

    with caplog.at_level("ERROR"):
        result = await arq_worker.scheduled_refresh_queue_process({"redis": "test"})

    assert result == {"claimed": 2}
    enqueue.assert_awaited_once()
    process.assert_awaited_once()
    assert "Refresh drain top-up failed" in caplog.text


@pytest.mark.parametrize(
    ("configured", "expected"),
    [(10, 10), (4, 4), (1, 4), (0, 4), (-5, 4), (32, 32), (500, 32), ("12", 12), ("bad", 10)],
)
def test_worker_max_jobs_comes_from_the_setting_and_is_clamped(monkeypatch, configured, expected):
    monkeypatch.setattr(settings, "ARQ_WORKER_MAX_JOBS", configured)

    assert arq_worker.worker_max_jobs() == expected


def test_worker_settings_max_jobs_uses_the_default_setting():
    assert arq_worker.WorkerSettings.max_jobs == arq_worker.worker_max_jobs() == 10


@pytest.mark.asyncio
async def test_data_preparation_wakeup_is_registered_and_not_schedule_gated(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_DATA_REFRESH_SCHEDULE_ENABLED", False)
    process = AsyncMock(return_value={"claimed": 1, "completed": 1})
    monkeypatch.setattr(data_tasks, "process_refresh_jobs", process)

    result = await arq_worker.task_process_refresh_jobs({"redis": "test"})

    assert result == {"claimed": 1, "completed": 1}
    process.assert_awaited_once_with({"redis": "test"})
    assert arq_worker.task_process_refresh_jobs in arq_worker.WorkerSettings.functions


@pytest.mark.asyncio
async def test_refresh_queue_does_not_retry_after_lease_is_lost(monkeypatch):
    # Neutral fake: this test is about lease-loss retry handling, not W1/MN reconciliation.
    monkeypatch.setattr(
        data_tasks, "refresh_derived_timeframe_if_needed", AsyncMock(return_value=False)
    )
    from app.services.market_refresh_queue import RefreshLeaseLostError

    session = _RefreshQueueSession()
    job = SimpleNamespace(
        id=7,
        capability="price_history",
        instrument_id=42,
        timeframe="D1",
        start_at=None,
        end_at=None,
        metadata_payload={},
        status="leased",
        next_attempt_at=None,
    )
    monkeypatch.setattr(data_tasks, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(data_tasks, "claim_refresh_jobs", AsyncMock(side_effect=[[job], []]))
    monkeypatch.setattr(data_tasks, "fetch_ohlcv", AsyncMock(return_value=[]))
    complete = AsyncMock(side_effect=RefreshLeaseLostError("reclaimed"))
    retry = AsyncMock()
    monkeypatch.setattr(data_tasks, "complete_refresh_job", complete)
    monkeypatch.setattr(data_tasks, "retry_refresh_job", retry)

    result = await data_tasks.process_refresh_jobs({})

    assert result == {
        "claimed": 1,
        "completed": 0,
        "retried": 0,
        "lease_lost": 1,
        "wakeup_scheduled": False,
        "budget_exhausted": False,
        "chain_capped": False,
    }
    complete.assert_awaited_once()
    summary = complete.await_args.kwargs["result_summary"]
    assert summary["instrument_id"] == 42
    assert summary["timeframe"] == "D1"
    assert summary["requested_end"] is None
    assert summary["bars_observed"] == 0
    assert summary["data_status"] == "empty"
    retry.assert_not_awaited()
    assert session.commits == 2  # Initial lease commit and read-only completion attempt.


@pytest.mark.asyncio
async def test_single_instrument_refresh_forwards_worker_redis_to_canonical_fetch(monkeypatch):
    session = _RefreshQueueSession()
    redis = object()
    calls = []

    async def fake_fetch(db, instrument, timeframe, start, **kwargs):
        calls.append((db, instrument.id, timeframe, start, kwargs))
        return ["bar-1", "bar-2"]

    monkeypatch.setattr("app.database.AsyncSessionLocal", lambda: session)
    monkeypatch.setattr("app.services.market_data.fetch_ohlcv", fake_fetch)

    result = await arq_worker.task_refresh_instrument_data({"redis": redis}, 42, "D1")

    assert result == {"bars_fetched": 2}
    assert len(calls) == 1
    assert calls[0][1:3] == (42, Timeframe.D1)
    assert calls[0][4] == {"redis": redis}


@pytest.mark.asyncio
async def test_tokenized_asset_refresh_is_explicitly_disabled_by_default(monkeypatch):
    monkeypatch.setattr(settings, "TOKENIZED_ASSET_REFRESH_ENABLED", False)

    result = await arq_worker.scheduled_tokenized_asset_refresh({})

    assert result == {"skipped": True, "reason": "tokenized refresh disabled"}


@pytest.mark.asyncio
async def test_tokenized_asset_refresh_delegates_to_bounded_task(monkeypatch):
    monkeypatch.setattr(settings, "TOKENIZED_ASSET_REFRESH_ENABLED", True)
    calls = []

    async def fake_refresh(ctx):
        calls.append(ctx)
        return {"status": "refreshed", "refreshed": 2}

    monkeypatch.setattr(data_tasks, "refresh_tokenized_asset_prices", fake_refresh)
    result = await arq_worker.scheduled_tokenized_asset_refresh({"redis": "test"})

    assert result == {"status": "refreshed", "refreshed": 2}
    assert calls == [{"redis": "test"}]


@pytest.mark.asyncio
async def test_tokenized_catalog_refresh_is_explicitly_disabled_by_default(monkeypatch):
    monkeypatch.setattr(settings, "TOKENIZED_CATALOG_REFRESH_ENABLED", False)

    result = await arq_worker.scheduled_tokenized_catalog_refresh({})

    assert result == {"skipped": True, "reason": "tokenized catalog refresh disabled"}


@pytest.mark.asyncio
async def test_tokenized_catalog_refresh_delegates_to_bounded_task(monkeypatch):
    monkeypatch.setattr(settings, "TOKENIZED_CATALOG_REFRESH_ENABLED", True)
    calls = []

    async def fake_refresh(ctx):
        calls.append(ctx)
        return {"status": "partial", "assets": 2}

    monkeypatch.setattr(data_tasks, "refresh_tokenized_asset_catalog", fake_refresh)
    result = await arq_worker.scheduled_tokenized_catalog_refresh({"redis": "test"})

    assert result == {"status": "partial", "assets": 2}
    assert calls == [{"redis": "test"}]


@pytest.mark.asyncio
async def test_tokenized_historical_refresh_is_explicitly_disabled_by_default(monkeypatch):
    monkeypatch.setattr(settings, "TOKENIZED_HISTORICAL_REFRESH_ENABLED", False)

    result = await arq_worker.scheduled_tokenized_historical_refresh({})

    assert result == {
        "skipped": True,
        "reason": "tokenized historical refresh disabled",
    }


@pytest.mark.asyncio
async def test_tokenized_historical_refresh_delegates_to_bounded_task(monkeypatch):
    monkeypatch.setattr(settings, "TOKENIZED_HISTORICAL_REFRESH_ENABLED", True)
    calls = []

    async def fake_refresh(ctx):
        calls.append(ctx)
        return {"status": "refreshed", "refreshed": 1}

    monkeypatch.setattr(data_tasks, "refresh_tokenized_historical_asset_prices", fake_refresh)
    result = await arq_worker.scheduled_tokenized_historical_refresh({"redis": "test"})

    assert result == {"status": "refreshed", "refreshed": 1}
    assert calls == [{"redis": "test"}]


@pytest.mark.asyncio
async def test_tokenized_event_refresh_is_explicitly_disabled_by_default(monkeypatch):
    monkeypatch.setattr(settings, "TOKENIZED_EVENT_REFRESH_ENABLED", False)

    result = await arq_worker.scheduled_tokenized_event_refresh({})

    assert result == {"skipped": True, "reason": "tokenized event refresh disabled"}


@pytest.mark.asyncio
async def test_tokenized_event_refresh_delegates_to_bounded_task(monkeypatch):
    monkeypatch.setattr(settings, "TOKENIZED_EVENT_REFRESH_ENABLED", True)
    calls = []

    async def fake_refresh(ctx):
        calls.append(ctx)
        return {"status": "refreshed", "events": 3}

    monkeypatch.setattr(data_tasks, "refresh_tokenized_corporate_actions", fake_refresh)
    result = await arq_worker.scheduled_tokenized_event_refresh({"redis": "test"})

    assert result == {"status": "refreshed", "events": 3}
    assert calls == [{"redis": "test"}]


@pytest.mark.asyncio
async def test_market_event_prelisting_is_explicitly_disabled_by_default(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_EVENTS_PRELISTING_ENABLED", False)

    result = await arq_worker.scheduled_market_event_prelisting({})

    assert result == {"skipped": True, "reason": "pre-listing materialization disabled"}


@pytest.mark.asyncio
async def test_market_event_prelisting_delegates_to_bounded_task(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_EVENTS_PRELISTING_ENABLED", True)
    calls = []

    async def fake_materialize(ctx):
        calls.append(ctx)
        return {"materialized": {"created": 2}, "promoted": {"promoted": 1}}

    monkeypatch.setattr(data_tasks, "materialize_market_event_prelisting", fake_materialize)

    result = await arq_worker.scheduled_market_event_prelisting({"redis": "test"})

    assert result == {"materialized": {"created": 2}, "promoted": {"promoted": 1}}
    assert calls == [{"redis": "test"}]


@pytest.mark.asyncio
async def test_edgar_issuer_universe_scan_is_explicitly_disabled_by_default(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_EVENTS_EDGAR_UNIVERSE_SCAN_ENABLED", False)

    result = await arq_worker.scheduled_edgar_ipo_universe_scan({})

    assert result == {"skipped": True, "reason": "EDGAR issuer-universe scan disabled"}


@pytest.mark.asyncio
async def test_edgar_issuer_universe_scan_delegates_to_bounded_task(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_EVENTS_EDGAR_UNIVERSE_SCAN_ENABLED", True)
    calls = []

    async def fake_scan(ctx):
        calls.append(ctx)
        return {"status": "partial", "issuers_considered": 50}

    monkeypatch.setattr(data_tasks, "refresh_edgar_ipo_pipeline_for_issuer_universe", fake_scan)

    result = await arq_worker.scheduled_edgar_ipo_universe_scan({"redis": "test"})

    assert result == {"status": "partial", "issuers_considered": 50}
    assert calls == [{"redis": "test"}]


def test_edgar_issuer_universe_scan_is_registered_in_worker_functions():
    assert arq_worker.scheduled_edgar_ipo_universe_scan in arq_worker.WorkerSettings.functions


@pytest.mark.asyncio
async def test_edgar_directory_scan_is_explicitly_disabled_by_default(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_EVENTS_EDGAR_DIRECTORY_SCAN_ENABLED", False)

    result = await arq_worker.scheduled_edgar_ipo_directory_scan({})

    assert result == {"skipped": True, "reason": "EDGAR SEC directory scan disabled"}


@pytest.mark.asyncio
async def test_edgar_directory_scan_delegates_to_bounded_task(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_EVENTS_EDGAR_DIRECTORY_SCAN_ENABLED", True)
    calls = []

    async def fake_scan(ctx):
        calls.append(ctx)
        return {"status": "partial", "directory_offset": 50}

    monkeypatch.setattr(data_tasks, "refresh_edgar_ipo_pipeline_for_sec_directory", fake_scan)

    result = await arq_worker.scheduled_edgar_ipo_directory_scan({"redis": "test"})

    assert result == {"status": "partial", "directory_offset": 50}
    assert calls == [{"redis": "test"}]


@pytest.mark.asyncio
async def test_edgar_scan_tasks_are_mutually_exclusive(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_EVENTS_EDGAR_UNIVERSE_SCAN_ENABLED", True)
    monkeypatch.setattr(settings, "MARKET_EVENTS_EDGAR_DIRECTORY_SCAN_ENABLED", True)

    issuer_result = await data_tasks.refresh_edgar_ipo_pipeline_for_issuer_universe({})
    directory_result = await data_tasks.refresh_edgar_ipo_pipeline_for_sec_directory({})

    assert issuer_result == {
        "skipped": True,
        "reason": "EDGAR issuer and SEC directory scans are mutually exclusive",
    }
    assert directory_result == issuer_result


@pytest.mark.asyncio
async def test_edgar_directory_scan_requires_reviewed_submissions_budget(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_EVENTS_EDGAR_DIRECTORY_SCAN_ENABLED", True)
    monkeypatch.setattr(settings, "MARKET_EVENTS_EDGAR_UNIVERSE_SCAN_ENABLED", False)
    monkeypatch.setattr(settings, "MARKET_EVENTS_EDGAR_DIRECTORY_SCAN_MAX_SUBMISSIONS_REQUESTS", 0)

    result = await data_tasks.refresh_edgar_ipo_pipeline_for_sec_directory({})

    assert result == {
        "skipped": True,
        "reason": "EDGAR SEC directory submissions request budget not reviewed",
    }


@pytest.mark.asyncio
async def test_edgar_directory_scan_rejects_unknown_materialization_mode(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_EVENTS_EDGAR_DIRECTORY_SCAN_ENABLED", True)
    monkeypatch.setattr(settings, "MARKET_EVENTS_EDGAR_UNIVERSE_SCAN_ENABLED", False)
    monkeypatch.setattr(settings, "MARKET_EVENTS_EDGAR_DIRECTORY_SCAN_MAX_SUBMISSIONS_REQUESTS", 1)
    monkeypatch.setattr(settings, "MARKET_EVENTS_EDGAR_DIRECTORY_SCAN_MAX_ISSUERS", 1)
    monkeypatch.setattr(
        settings,
        "MARKET_EVENTS_EDGAR_DIRECTORY_SCAN_ISSUER_MATERIALIZATION_MODE",
        "update_existing",
    )

    result = await data_tasks.refresh_edgar_ipo_pipeline_for_sec_directory({})

    assert result == {
        "skipped": True,
        "reason": "EDGAR SEC directory issuer materialization mode is invalid",
    }


@pytest.mark.asyncio
async def test_edgar_directory_scan_passes_exact_reviewed_cycle_count(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_EVENTS_EDGAR_DIRECTORY_SCAN_ENABLED", True)
    monkeypatch.setattr(settings, "MARKET_EVENTS_EDGAR_UNIVERSE_SCAN_ENABLED", False)
    monkeypatch.setattr(settings, "MARKET_EVENTS_EDGAR_DIRECTORY_SCAN_MAX_SUBMISSIONS_REQUESTS", 3)
    monkeypatch.setattr(settings, "MARKET_EVENTS_EDGAR_DIRECTORY_SCAN_MAX_ISSUERS", 2)
    monkeypatch.setattr(
        settings, "MARKET_EVENTS_EDGAR_DIRECTORY_SCAN_ISSUER_MATERIALIZATION_MODE", "create_missing"
    )
    monkeypatch.setattr(settings, "MARKET_EVENTS_EDGAR_DIRECTORY_SCAN_REVIEWED_CYCLE_COUNT", 17)
    calls = []

    class FakeSessionContext:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *_args):
            return False

    async def fake_refresh(db, **kwargs):
        calls.append((db, kwargs))
        return {"status": "blocked", "completed_cycle_count": 17}

    monkeypatch.setattr(data_tasks, "AsyncSessionLocal", FakeSessionContext)
    monkeypatch.setattr(
        "app.services.market_event_edgar_scan.refresh_edgar_ipo_pipeline_for_sec_directory",
        fake_refresh,
    )
    result = await data_tasks.refresh_edgar_ipo_pipeline_for_sec_directory({})

    assert result == {"status": "blocked", "completed_cycle_count": 17}
    assert calls[0][1]["issuer_materialization_reviewed_cycle_count"] == 17
    assert calls[0][1]["issuer_materialization_mode"] == "create_missing"


def test_edgar_directory_scan_is_registered_in_worker_functions():
    assert arq_worker.scheduled_edgar_ipo_directory_scan in arq_worker.WorkerSettings.functions


def test_market_event_prelisting_is_registered_in_worker_functions():
    assert arq_worker.scheduled_market_event_prelisting in arq_worker.WorkerSettings.functions


@pytest.mark.asyncio
async def test_market_universe_reconciliation_skips_when_disabled(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_UNIVERSE_RECONCILIATION_ENABLED", False)
    calls = []

    async def fake_reconcile(ctx):
        calls.append(ctx)
        return {"status": "reconciled"}

    monkeypatch.setattr(data_tasks, "reconcile_market_universe", fake_reconcile)

    result = await arq_worker.scheduled_market_universe_reconciliation({"redis": "test"})

    assert result == {"skipped": True, "reason": "market-universe reconciliation disabled"}
    assert calls == []


@pytest.mark.asyncio
async def test_market_universe_reconciliation_delegates_when_enabled(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_UNIVERSE_RECONCILIATION_ENABLED", True)
    calls = []

    async def fake_reconcile(ctx):
        calls.append(ctx)
        return {"status": "complete", "coverage": {"completed": 2}}

    monkeypatch.setattr(data_tasks, "reconcile_market_universe", fake_reconcile)

    result = await arq_worker.scheduled_market_universe_reconciliation({"redis": "test"})

    assert result == {"status": "complete", "coverage": {"completed": 2}}
    assert calls == [{"redis": "test"}]


def test_market_universe_reconciliation_cron_is_daily_and_flag_guarded(monkeypatch):
    schedule_flags = (
        "INSTRUMENT_SYNC_SCHEDULE_ENABLED",
        "MARKET_DATA_REFRESH_SCHEDULE_ENABLED",
        "ETF_HOLDINGS_REFRESH_ENABLED",
        "ETF_HOLDINGS_SEC_BACKFILL_ENABLED",
        "ETF_HOLDINGS_CLASSIFICATION_REFRESH_ENABLED",
        "BENCHMARK_FAMILY_HOLDINGS_REFRESH_ENABLED",
        "CORE_WORKSTATION_BOOTSTRAP_ENABLED",
        "PROVIDER_AVAILABILITY_MONITOR_ENABLED",
        "TOKENIZED_ASSET_REFRESH_ENABLED",
        "TOKENIZED_CATALOG_REFRESH_ENABLED",
        "TOKENIZED_HISTORICAL_REFRESH_ENABLED",
        "TOKENIZED_EVENT_REFRESH_ENABLED",
        "MARKET_EVENTS_REFRESH_ENABLED",
        "MARKET_EVENTS_EDGAR_UNIVERSE_SCAN_ENABLED",
        "MARKET_EVENTS_EDGAR_DIRECTORY_SCAN_ENABLED",
        "MARKET_EVENTS_PRELISTING_ENABLED",
        "MARKET_UNIVERSE_RECONCILIATION_ENABLED",
        "PROVIDER_ACCOUNT_USAGE_REFRESH_ENABLED",
    )
    original_values = {name: getattr(settings, name) for name in schedule_flags}
    try:
        for name in schedule_flags:
            monkeypatch.setattr(settings, name, False)
        monkeypatch.setattr(settings, "MARKET_UNIVERSE_RECONCILIATION_ENABLED", False)
        importlib.reload(arq_worker)
        assert not any(
            job.coroutine is arq_worker.scheduled_market_universe_reconciliation
            for job in arq_worker.WorkerSettings.cron_jobs
        )

        monkeypatch.setattr(settings, "MARKET_UNIVERSE_RECONCILIATION_ENABLED", True)
        importlib.reload(arq_worker)
        matching_jobs = [
            job
            for job in arq_worker.WorkerSettings.cron_jobs
            if job.coroutine is arq_worker.scheduled_market_universe_reconciliation
        ]

        assert len(matching_jobs) == 1
        assert matching_jobs[0].hour == 21
        assert matching_jobs[0].minute == 0
        assert matching_jobs[0].timeout_s == arq_worker.UNIVERSE_RECONCILIATION_TIMEOUT_SECONDS
        assert (
            arq_worker.UNIVERSE_RECONCILIATION_TIMEOUT_SECONDS
            > arq_worker.WorkerSettings.job_timeout
        )
    finally:
        for name, value in original_values.items():
            monkeypatch.setattr(settings, name, value)
        importlib.reload(arq_worker)


@pytest.mark.asyncio
async def test_market_events_refresh_skips_when_disabled(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_EVENTS_REFRESH_ENABLED", False)
    result = await arq_worker.scheduled_market_events_refresh({"redis": "test"})
    assert result == {"skipped": True, "reason": "market-events refresh disabled"}


@pytest.mark.asyncio
async def test_market_events_refresh_delegates_to_bounded_task(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_EVENTS_REFRESH_ENABLED", True)
    calls = []

    async def fake_refresh(ctx):
        calls.append(ctx)
        return {"status": "refreshed", "events": 4}

    monkeypatch.setattr(data_tasks, "refresh_market_events", fake_refresh)
    result = await arq_worker.scheduled_market_events_refresh({"redis": "test"})

    assert result == {"status": "refreshed", "events": 4}
    assert calls == [{"redis": "test"}]


def test_worker_registers_history_refresh_function():
    assert arq_worker.scheduled_daily_history_refresh in arq_worker.WorkerSettings.functions
    assert arq_worker.scheduled_refresh_queue_process in arq_worker.WorkerSettings.functions
    assert arq_worker.scheduled_tokenized_asset_refresh in arq_worker.WorkerSettings.functions
    assert arq_worker.scheduled_tokenized_catalog_refresh in arq_worker.WorkerSettings.functions
    assert arq_worker.scheduled_tokenized_historical_refresh in arq_worker.WorkerSettings.functions
    assert arq_worker.scheduled_tokenized_event_refresh in arq_worker.WorkerSettings.functions
    assert arq_worker.scheduled_market_events_refresh in arq_worker.WorkerSettings.functions


@pytest.mark.asyncio
async def test_benchmark_family_dated_refresh_delegates_to_bounded_task(monkeypatch):
    from app.tasks import etf_holdings_tasks

    calls = []

    async def fake_refresh(ctx):
        calls.append(ctx)
        return {"refreshed": 8}

    monkeypatch.setattr(etf_holdings_tasks, "refresh_benchmark_family_holdings_task", fake_refresh)

    result = await arq_worker.scheduled_benchmark_family_holdings_refresh({"redis": "r"})

    assert result == {"refreshed": 8}
    assert calls == [{"redis": "r"}]


def test_worker_registers_benchmark_family_dated_refresh_function():
    assert (
        arq_worker.scheduled_benchmark_family_holdings_refresh
        in arq_worker.WorkerSettings.functions
    )


@pytest.mark.asyncio
async def test_scheduled_family_unit_refreshes_one_family_and_queues_history(monkeypatch):
    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def begin_nested(self):
            return _AsyncNested()

        async def commit(self):
            return None

    refresh_calls = []
    queue_calls = []

    async def fake_refresh(_db, *, family_key, requested_date, roles):
        refresh_calls.append((family_key, requested_date.isoformat(), roles))
        return {
            "family_key": family_key,
            "requested_date": requested_date,
            "roles": roles,
            "refreshed": 1,
            "unavailable": 0,
            "failed": 0,
            "legs": [{"status": "refreshed", "snapshot_id": 12}],
        }

    async def fake_queue(_db, redis, snapshot_ids):
        queue_calls.append((redis, snapshot_ids))
        return {"status": "queued", "queued": 4, "already_queued": 0}

    monkeypatch.setattr("app.database.AsyncSessionLocal", lambda: Session())
    monkeypatch.setattr(
        "app.services.etf_holdings_refresh.refresh_benchmark_family_holdings_for_date",
        fake_refresh,
    )
    monkeypatch.setattr(
        "app.services.benchmark_family_history.queue_snapshot_member_history",
        fake_queue,
    )

    result = await arq_worker.task_refresh_scheduled_benchmark_family_holdings_unit(
        {"redis": "redis"}, "sp500", "2026-07-31", ["cap_weight", "equal_weight"]
    )

    assert refresh_calls == [("sp500", "2026-07-31", ["cap_weight", "equal_weight"])]
    assert queue_calls == [("redis", [12])]
    assert result["requested_date"] == "2026-07-31"
    assert result["snapshot_ids"] == [12]
    assert result["history_queue"]["queued"] == 4


def test_worker_registers_scheduled_family_unit_function():
    assert (
        arq_worker.task_refresh_scheduled_benchmark_family_holdings_unit
        in arq_worker.WorkerSettings.functions
    )


@pytest.mark.asyncio
async def test_family_holdings_refresh_worker_persists_each_unit_and_aggregates_results(
    monkeypatch,
):
    from types import SimpleNamespace

    run = SimpleNamespace(
        id=7,
        family_keys=["sp500", "nasdaq100"],
        roles=["cap_weight"],
        requested_dates=["2026-03-31", "2026-06-30"],
        total_units=4,
        completed_units=0,
        refreshed_count=0,
        unavailable_count=0,
        failed_count=0,
        status="queued",
        cancel_requested=False,
        progress={"units": []},
        started_at=None,
        finished_at=None,
    )
    session = _RefreshRunSession(run)
    calls = []

    async def fake_refresh(_db, *, family_key, requested_date, roles):
        calls.append((family_key, requested_date.isoformat(), roles))
        if family_key == "nasdaq100" and requested_date.isoformat() == "2026-03-31":
            return {
                "refreshed": 0,
                "unavailable": 0,
                "failed": 1,
                "legs": [],
                "error": "route unavailable",
            }
        return {"refreshed": 1, "unavailable": 0, "failed": 0, "legs": []}

    class SessionFactory:
        def __call__(self):
            return session

    monkeypatch.setattr("app.database.AsyncSessionLocal", SessionFactory())
    monkeypatch.setattr(
        "app.services.etf_holdings_refresh.refresh_benchmark_family_holdings_for_date",
        fake_refresh,
    )

    result = await arq_worker.task_refresh_benchmark_family_holdings_run({}, run.id)

    assert result == {
        "status": "completed",
        "run_id": 7,
        "completed_units": 4,
        "refreshed": 3,
        "unavailable": 0,
        "failed": 1,
    }
    assert run.status == "completed"
    assert run.completed_units == 4
    assert run.refreshed_count == 3
    assert run.failed_count == 1
    assert run.progress["status"] == "completed"
    assert len(run.progress["units"]) == 4
    assert calls == [
        ("sp500", "2026-03-31", ["cap_weight"]),
        ("nasdaq100", "2026-03-31", ["cap_weight"]),
        ("sp500", "2026-06-30", ["cap_weight"]),
        ("nasdaq100", "2026-06-30", ["cap_weight"]),
    ]
    assert session.commits == 6


@pytest.mark.asyncio
async def test_family_holdings_refresh_worker_honours_durable_cancellation(monkeypatch):
    from types import SimpleNamespace

    run = SimpleNamespace(
        id=8,
        family_keys=["sp500"],
        roles=["cap_weight"],
        requested_dates=["2026-06-30"],
        total_units=1,
        completed_units=0,
        refreshed_count=0,
        unavailable_count=0,
        failed_count=0,
        status="queued",
        cancel_requested=True,
        progress={"units": []},
        started_at=None,
        finished_at=None,
    )
    session = _RefreshRunSession(run)
    monkeypatch.setattr("app.database.AsyncSessionLocal", lambda: session)

    async def fail_if_called(*_args, **_kwargs):
        raise AssertionError("canceled runs must not call the provider-backed refresh")

    monkeypatch.setattr(
        "app.services.etf_holdings_refresh.refresh_benchmark_family_holdings_for_date",
        fail_if_called,
    )

    result = await arq_worker.task_refresh_benchmark_family_holdings_run({}, run.id)

    assert result == {"status": "canceled", "run_id": 8}
    assert run.status == "canceled"
    assert run.progress["cancel_requested"] is True


@pytest.mark.asyncio
async def test_family_holdings_refresh_worker_handoffs_refreshed_snapshots_to_member_history(
    monkeypatch,
):
    from types import SimpleNamespace

    run = SimpleNamespace(
        id=9,
        family_keys=["sp500"],
        roles=["cap_weight"],
        requested_dates=["2026-06-30"],
        total_units=1,
        completed_units=0,
        refreshed_count=0,
        unavailable_count=0,
        failed_count=0,
        status="queued",
        cancel_requested=False,
        progress={"units": []},
        started_at=None,
        finished_at=None,
    )
    session = _RefreshRunSession(run)
    queue_calls = []

    async def fake_refresh(_db, *, family_key, requested_date, roles):
        assert (family_key, requested_date.isoformat(), roles) == (
            "sp500",
            "2026-06-30",
            ["cap_weight"],
        )
        return {
            "refreshed": 1,
            "unavailable": 0,
            "failed": 0,
            "legs": [{"role": "cap_weight", "status": "refreshed", "snapshot_id": 101}],
        }

    async def fake_queue(_db, redis, snapshot_ids):
        queue_calls.append((redis, snapshot_ids))
        return {"status": "queued", "queued": 3, "already_queued": 1}

    monkeypatch.setattr("app.database.AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(
        "app.services.etf_holdings_refresh.refresh_benchmark_family_holdings_for_date",
        fake_refresh,
    )
    monkeypatch.setattr(
        "app.services.benchmark_family_history.queue_snapshot_member_history",
        fake_queue,
    )

    redis = object()
    result = await arq_worker.task_refresh_benchmark_family_holdings_run({"redis": redis}, run.id)

    assert result["status"] == "completed"
    assert queue_calls == [(redis, [101])]
    assert run.progress["units"][0]["history_queue"] == {
        "status": "queued",
        "queued": 3,
        "already_queued": 1,
    }


@pytest.mark.asyncio
async def test_etf_classification_refresh_is_explicitly_disabled_by_default(monkeypatch):
    monkeypatch.setattr(settings, "ETF_HOLDINGS_CLASSIFICATION_REFRESH_ENABLED", False)

    result = await arq_worker.scheduled_etf_holdings_classification_refresh({})

    assert result == {"skipped": True, "reason": "classification refresh disabled"}


@pytest.mark.asyncio
async def test_etf_classification_refresh_delegates_to_bounded_task(monkeypatch):
    monkeypatch.setattr(settings, "ETF_HOLDINGS_CLASSIFICATION_REFRESH_ENABLED", True)
    from app.tasks import etf_holdings_tasks

    calls = []

    async def fake_refresh(ctx):
        calls.append(ctx)
        return {"processed": 2, "enriched": 8, "remaining": 1}

    monkeypatch.setattr(
        etf_holdings_tasks, "reconcile_etf_holdings_classifications_task", fake_refresh
    )

    result = await arq_worker.scheduled_etf_holdings_classification_refresh({"redis": "test"})

    assert result["processed"] == 2
    assert calls == [{"redis": "test"}]


def test_worker_registers_etf_classification_refresh_function():
    assert (
        arq_worker.scheduled_etf_holdings_classification_refresh
        in arq_worker.WorkerSettings.functions
    )


@pytest.mark.asyncio
async def test_etf_capability_canary_delegates_to_bounded_task(monkeypatch):
    from app.tasks import etf_holdings_tasks

    calls = []

    async def fake_canary(ctx):
        calls.append(ctx)
        return {"checked": 2}

    monkeypatch.setattr(etf_holdings_tasks, "etf_holdings_capability_canary_task", fake_canary)

    result = await arq_worker.scheduled_etf_holdings_capability_canary({"redis": "test"})

    assert result == {"checked": 2}
    assert calls == [{"redis": "test"}]


def test_worker_registers_etf_capability_canary_function():
    assert (
        arq_worker.scheduled_etf_holdings_capability_canary in arq_worker.WorkerSettings.functions
    )


@pytest.mark.asyncio
async def test_core_workstation_bootstrap_delegates_when_enabled(monkeypatch):
    monkeypatch.setattr(settings, "CORE_WORKSTATION_BOOTSTRAP_ENABLED", True)
    calls = []

    async def fake_bootstrap(ctx):
        calls.append(ctx)
        return {"skipped": False, "history": {}, "holdings": {}}

    monkeypatch.setattr(arq_worker, "task_bootstrap_core_workstation", fake_bootstrap)

    result = await arq_worker.scheduled_core_workstation_bootstrap({"redis": "test"})

    assert result["skipped"] is False
    assert calls == [{"redis": "test"}]


@pytest.mark.asyncio
async def test_core_workstation_task_queues_shared_preparation_requests(monkeypatch):
    from app.tasks import data_tasks

    calls = []

    async def fake_enqueue(ctx, *, include_discovered):
        calls.append((ctx, include_discovered))
        return {"queued": 3, "default": 3, "background": 0}

    monkeypatch.setattr(data_tasks, "enqueue_workstation_maintenance", fake_enqueue)
    result = await arq_worker.task_bootstrap_core_workstation({"redis": "test"})

    assert result["queued"] == 3
    assert calls == [({"redis": "test"}, False)]


@pytest.mark.asyncio
async def test_core_workstation_bootstrap_is_explicitly_skippable(monkeypatch):
    monkeypatch.setattr(settings, "CORE_WORKSTATION_BOOTSTRAP_ENABLED", False)

    result = await arq_worker.scheduled_core_workstation_bootstrap({})

    assert result == {"skipped": True, "reason": "bootstrap disabled"}


@pytest.mark.asyncio
async def test_worker_startup_queues_bootstrap_without_running_it_inline(monkeypatch):
    monkeypatch.setattr(settings, "CORE_WORKSTATION_BOOTSTRAP_ENABLED", True)
    calls = []

    class FakeRedis:
        async def enqueue_job(self, function, *args, **kwargs):
            calls.append((function, args, kwargs))
            return "job-1"

    async def fail_if_called(_ctx):
        raise AssertionError("startup must not run the provider sweep inline")

    monkeypatch.setattr(arq_worker, "task_bootstrap_core_workstation", fail_if_called)
    await arq_worker.worker_startup({"redis": FakeRedis()})

    assert calls == [
        (
            "task_bootstrap_core_workstation",
            (),
            {"_job_id": "core-workstation-bootstrap-startup-v5", "_expires": 3600},
        )
    ]


@pytest.mark.asyncio
async def test_worker_startup_does_not_fail_when_redis_is_unavailable(monkeypatch):
    monkeypatch.setattr(settings, "CORE_WORKSTATION_BOOTSTRAP_ENABLED", True)
    await arq_worker.worker_startup({})


def test_worker_registers_core_bootstrap_and_startup_hook():
    assert arq_worker.task_bootstrap_core_workstation in arq_worker.WorkerSettings.functions
    assert arq_worker.WorkerSettings.on_startup is arq_worker.worker_startup


@pytest.mark.asyncio
async def test_provider_availability_schedules_are_disabled_without_explicit_live_flags(
    monkeypatch,
):
    monkeypatch.setattr(settings, "PROVIDER_AVAILABILITY_MONITOR_ENABLED", False)
    monkeypatch.setattr(settings, "PROVIDER_AVAILABILITY_LIVE_ENABLED", False)

    assert await arq_worker.scheduled_daily_provider_availability({}) == {"status": "disabled"}
    assert await arq_worker.scheduled_weekly_provider_availability({}) == {"status": "disabled"}


@pytest.mark.asyncio
async def test_provider_account_usage_refresh_is_disabled_by_default(monkeypatch):
    monkeypatch.setattr(settings, "PROVIDER_ACCOUNT_USAGE_REFRESH_ENABLED", False)

    assert await arq_worker.scheduled_provider_account_usage_refresh({}) == {
        "skipped": True,
        "reason": "provider account-usage refresh disabled",
    }


@pytest.mark.asyncio
async def test_provider_account_usage_refresh_task_uses_only_explicit_deduplicated_providers(
    monkeypatch,
):
    monkeypatch.setattr(settings, "PROVIDER_ACCOUNT_USAGE_REFRESH_ENABLED", True)
    monkeypatch.setattr(
        settings,
        "PROVIDER_ACCOUNT_USAGE_REFRESH_PROVIDERS",
        ["marketdata_app", " marketdata_app ", ""],
    )
    calls = []
    resume = AsyncMock(return_value=0)
    monkeypatch.setattr(data_tasks, "resume_native_usage_held_identity_jobs", resume)

    class SessionContext:
        async def __aenter__(self):
            return "db"

        async def __aexit__(self, *_args):
            return None

    async def fake_refresh(db, *, provider_name):
        calls.append((db, provider_name))
        return {"status": "refreshed", "providers": [provider_name, provider_name]}

    monkeypatch.setattr(data_tasks, "AsyncSessionLocal", lambda: SessionContext())
    monkeypatch.setattr(
        "app.services.provider_account_usage.refresh_provider_account_usage",
        fake_refresh,
    )

    result = await data_tasks.refresh_provider_account_usage_snapshots({})

    assert result == {
        "providers": ["marketdata_app"],
        "results": [{"status": "refreshed", "providers": ["marketdata_app", "marketdata_app"]}],
    }
    assert calls == [("db", "marketdata_app")]
    resume.assert_awaited_once_with("db", provider_name="marketdata_app")


@pytest.mark.asyncio
async def test_provider_account_usage_refresh_continues_after_one_provider_failure(monkeypatch):
    monkeypatch.setattr(settings, "PROVIDER_ACCOUNT_USAGE_REFRESH_ENABLED", True)
    monkeypatch.setattr(
        settings,
        "PROVIDER_ACCOUNT_USAGE_REFRESH_PROVIDERS",
        ["first_provider", "second_provider"],
    )

    class SessionContext:
        async def __aenter__(self):
            return "db"

        async def __aexit__(self, *_args):
            return None

    calls = []
    resume = AsyncMock(return_value=0)
    monkeypatch.setattr(data_tasks, "resume_native_usage_held_identity_jobs", resume)

    async def fake_refresh(_db, *, provider_name):
        calls.append(provider_name)
        if provider_name == "first_provider":
            raise RuntimeError("provider credential rejected")
        return {"status": "refreshed", "providers": [provider_name]}

    monkeypatch.setattr(data_tasks, "AsyncSessionLocal", lambda: SessionContext())
    monkeypatch.setattr(
        "app.services.provider_account_usage.refresh_provider_account_usage",
        fake_refresh,
    )

    result = await data_tasks.refresh_provider_account_usage_snapshots({})

    assert calls == ["first_provider", "second_provider"]
    assert result["results"][0]["status"] == "failed"
    assert result["results"][0]["failures"][0]["provider"] == "first_provider"
    assert result["results"][1] == {
        "status": "refreshed",
        "providers": ["second_provider"],
    }
    resume.assert_awaited_once_with("db", provider_name="second_provider")


def test_provider_account_usage_refresh_is_registered_only_as_an_opt_in_cron(monkeypatch):
    original_enabled = settings.PROVIDER_ACCOUNT_USAGE_REFRESH_ENABLED
    try:
        monkeypatch.setattr(settings, "PROVIDER_ACCOUNT_USAGE_REFRESH_ENABLED", False)
        importlib.reload(arq_worker)
        assert (
            arq_worker.scheduled_provider_account_usage_refresh
            in arq_worker.WorkerSettings.functions
        )
        assert not any(
            job.coroutine is arq_worker.scheduled_provider_account_usage_refresh
            for job in arq_worker.WorkerSettings.cron_jobs
        )
        monkeypatch.setattr(settings, "PROVIDER_ACCOUNT_USAGE_REFRESH_ENABLED", True)
        importlib.reload(arq_worker)
        matching_jobs = [
            job
            for job in arq_worker.WorkerSettings.cron_jobs
            if job.coroutine is arq_worker.scheduled_provider_account_usage_refresh
        ]
        assert len(matching_jobs) == 1
        assert matching_jobs[0].hour == 15
        assert matching_jobs[0].minute == 0
    finally:
        monkeypatch.setattr(settings, "PROVIDER_ACCOUNT_USAGE_REFRESH_ENABLED", original_enabled)
        importlib.reload(arq_worker)


@pytest.mark.asyncio
async def test_provider_availability_schedules_delegate_to_the_expected_mode(monkeypatch):
    monkeypatch.setattr(settings, "PROVIDER_AVAILABILITY_MONITOR_ENABLED", True)
    monkeypatch.setattr(settings, "PROVIDER_AVAILABILITY_LIVE_ENABLED", True)
    calls = []

    class SessionContext:
        async def __aenter__(self):
            return "db"

        async def __aexit__(self, *_args):
            return None

    async def fake_run(db, mode, *, application_version):
        calls.append((db, mode, application_version))
        return {"mode": mode}

    from app.services import provider_availability

    monkeypatch.setattr("app.database.AsyncSessionLocal", lambda: SessionContext())
    monkeypatch.setattr(provider_availability, "run_availability_probes", fake_run)

    assert await arq_worker.scheduled_daily_provider_availability({}) == {"mode": "daily_core"}
    assert await arq_worker.scheduled_weekly_provider_availability({}) == {
        "mode": "weekly_supported_sweep"
    }
    assert calls == [
        ("db", "daily_core", settings.APP_ENV),
        ("db", "weekly_supported_sweep", settings.APP_ENV),
    ]


def test_configure_worker_logging_routes_app_logs_to_a_handler(monkeypatch):
    import logging

    from app.workers import arq_worker

    monkeypatch.setattr(arq_worker.settings, "LOG_LEVEL", "INFO")
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    try:
        root.handlers = []
        arq_worker.configure_worker_logging()
        assert root.handlers, "worker logs must reach a handler"
        assert root.level == logging.INFO
        assert (
            logging.getLogger("app.services.provider_runtime").getEffectiveLevel() == logging.INFO
        )
    finally:
        root.handlers = saved_handlers
        root.setLevel(saved_level)


@pytest.mark.asyncio
async def test_options_refresh_is_explicitly_disabled_by_default(monkeypatch):
    monkeypatch.setattr(settings, "OPTIONS_REFRESH_ENABLED", False)

    result = await arq_worker.scheduled_options_refresh({})

    assert result == {"skipped": True, "reason": "options refresh disabled"}


@pytest.mark.asyncio
async def test_options_refresh_delegates_to_bounded_task(monkeypatch):
    monkeypatch.setattr(settings, "OPTIONS_REFRESH_ENABLED", True)
    fake = AsyncMock(return_value={"underlyings_refreshed": 1})
    monkeypatch.setattr(data_tasks, "refresh_options_data_task", fake)

    result = await arq_worker.scheduled_options_refresh({"redis": "test"})

    assert result == {"underlyings_refreshed": 1}
    fake.assert_awaited_once_with({"redis": "test"})


def test_tracking_retention_cron_is_registered_by_default():
    from app.workers import arq_worker

    jobs = [
        job
        for job in arq_worker.WorkerSettings.cron_jobs
        if job.coroutine is arq_worker.scheduled_refresh_tracking_retention
    ]

    assert len(jobs) == 1
    assert jobs[0].minute == {11, 41}
    assert arq_worker.scheduled_refresh_tracking_retention in arq_worker.WorkerSettings.functions


def test_bar_observation_retention_cron_is_registered_by_default():
    from app.workers import arq_worker

    jobs = [
        job
        for job in arq_worker.WorkerSettings.cron_jobs
        if job.coroutine is arq_worker.scheduled_bar_observation_retention
    ]

    assert len(jobs) == 1
    assert jobs[0].minute == {26, 56}
    assert arq_worker.scheduled_bar_observation_retention in arq_worker.WorkerSettings.functions


def test_alpaca_sip_d1_backfill_cron_is_registered_clear_of_other_minutes():
    from app.workers import arq_worker

    jobs = [
        job
        for job in arq_worker.WorkerSettings.cron_jobs
        if job.coroutine is arq_worker.scheduled_alpaca_sip_d1_backfill
    ]

    assert len(jobs) == 1
    assert jobs[0].minute == {17, 47}
    assert arq_worker.scheduled_alpaca_sip_d1_backfill in arq_worker.WorkerSettings.functions


def _registered_worker_function(name: str):
    from app.workers.arq_worker import WorkerSettings

    for function in WorkerSettings.functions:
        if getattr(function, "name", None) == name:
            return function.coroutine
    raise AssertionError(f"{name} is not registered on WorkerSettings")


def test_worker_wrappers_match_same_named_task_signatures():
    """A wrapper registered under a data_tasks job name must accept that job's arguments."""

    import inspect

    from app.tasks import data_tasks
    from app.workers.arq_worker import WorkerSettings

    checked = 0
    for function in WorkerSettings.functions:
        target = getattr(data_tasks, getattr(function, "name", ""), None)
        if target is None or target is function.coroutine:
            continue
        if not inspect.iscoroutinefunction(target):
            continue
        wrapper_params = list(inspect.signature(function.coroutine).parameters)[1:]
        target_params = list(inspect.signature(target).parameters)[1:]
        assert wrapper_params == target_params, function.name
        checked += 1
    assert checked >= 1


@pytest.mark.asyncio
async def test_registered_universe_unit_job_accepts_enqueued_arguments(monkeypatch):
    """The cron enqueues (units, index, day); the registered job must run with them."""

    from app.tasks import data_tasks

    enqueued: list[tuple] = []

    class _Redis:
        async def enqueue_job(self, name, *args, **kwargs):
            enqueued.append((name, args))
            return object()

    plan = [["alpaca"], ["edgar"]]
    await data_tasks._enqueue_universe_unit(_Redis(), "2026-12-07", plan, 0)
    assert enqueued and enqueued[0][0] == data_tasks.UNIVERSE_UNIT_JOB

    received: list[tuple] = []

    async def _fake_unit(ctx, units, index, day):
        received.append((units, index, day))
        return {"ok": True}

    monkeypatch.setattr(data_tasks, "reconcile_market_universe_unit", _fake_unit)
    job = _registered_worker_function(data_tasks.UNIVERSE_UNIT_JOB)
    assert await job({}, *enqueued[0][1]) == {"ok": True}
    assert received == [(plan, 0, "2026-12-07")]
