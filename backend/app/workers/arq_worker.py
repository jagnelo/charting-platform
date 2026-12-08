"""
ARQ worker — async task queue backed by Redis.
Run with: python -m app.workers.arq_worker
Or via the dedicated Docker container.

Tasks defined here are enqueued by routers/services and executed here
in separate worker processes, keeping the FastAPI server non-blocking.
"""

import logging
from dataclasses import replace
from datetime import UTC, datetime

from arq import cron, func
from arq.connections import RedisSettings

from app.config import clamped_worker_max_jobs, settings

logger = logging.getLogger(__name__)


# ── Task implementations ──────────────────────────────────────────────────────


async def task_bulk_fetch_instrument(
    ctx: dict,
    instrument_id: int,
    timeframes: list[str] | None = None,
    run_id: int | None = None,
    end: str | None = None,
):
    """
    ARQ task: pull maximum available history for one instrument.
    Enqueued automatically when a new instrument is registered.
    """
    from app.database import AsyncSessionLocal
    from app.models.instrument import Instrument
    from app.models.ohlcv import Timeframe
    from app.services.bulk_fetch import bulk_fetch_instrument, refresh_cancel_key

    async with AsyncSessionLocal() as db:
        instrument = await db.get(Instrument, instrument_id)
        if instrument is None:
            logger.warning(f"bulk_fetch: instrument {instrument_id} not found")
            return

        tf_list = [Timeframe(tf) for tf in timeframes] if timeframes else None
        summary = await bulk_fetch_instrument(
            db,
            instrument,
            tf_list,
            redis=ctx.get("redis"),
            cancel_key=refresh_cancel_key(run_id) if run_id is not None else None,
            end=datetime.fromisoformat(end) if end else None,
        )
        logger.info(f"bulk_fetch complete for {instrument.symbol}: {summary}")
        return summary


async def task_refresh_benchmark_family_history(
    ctx: dict, instrument_ids: list[int], timeframes: list[str] | None = None
):
    """Compatibility task for callers that submit a bounded family batch.

    The HTTP maintenance route currently submits the existing per-instrument task
    directly.  Keeping this small batch entry point makes scheduled/admin callers
    able to use the same contract without adding provider logic to the router.
    """

    results = []
    for instrument_id in instrument_ids:
        results.append(await task_bulk_fetch_instrument(ctx, instrument_id, timeframes=timeframes))
    return {"instrument_count": len(instrument_ids), "results": results}


async def task_refresh_benchmark_family_holdings_run(ctx: dict, run_id: int):
    """Execute one durable provider-backed family holdings refresh unit at a time."""

    from datetime import date, datetime

    from app.database import AsyncSessionLocal
    from app.models.benchmark_family_history import BenchmarkFamilyHoldingsRefreshRun
    from app.services.benchmark_family_history import queue_snapshot_member_history
    from app.services.etf_holdings_refresh import refresh_benchmark_family_holdings_for_date

    async with AsyncSessionLocal() as db:
        run = await db.get(BenchmarkFamilyHoldingsRefreshRun, run_id)
        if run is None:
            logger.warning("benchmark-family-holdings-refresh: run %s not found", run_id)
            return {"status": "missing", "run_id": run_id}
        if run.status in {"completed", "canceled", "failed"}:
            return {"status": run.status, "run_id": run_id}

        run.status = "running"
        run.started_at = run.started_at or datetime.now(UTC)
        run.progress = {
            **(run.progress or {}),
            "status": "running",
            "total_units": run.total_units,
        }
        await db.commit()

        for requested_date_text in run.requested_dates or []:
            requested_date = date.fromisoformat(str(requested_date_text))
            for family_key in run.family_keys or []:
                run = await db.get(BenchmarkFamilyHoldingsRefreshRun, run_id)
                if run is None:
                    return {"status": "missing", "run_id": run_id}
                if run.cancel_requested or run.status == "canceled":
                    run.status = "canceled"
                    run.finished_at = datetime.now(UTC)
                    run.progress = {
                        **(run.progress or {}),
                        "status": "canceled",
                        "cancel_requested": True,
                    }
                    await db.commit()
                    return {"status": "canceled", "run_id": run_id}

                try:
                    async with db.begin_nested():
                        summary = await refresh_benchmark_family_holdings_for_date(
                            db,
                            family_key=str(family_key),
                            requested_date=requested_date,
                            roles=list(run.roles or []),
                        )
                except Exception as exc:  # noqa: BLE001 - retain per-unit failure evidence.
                    summary = {
                        "family_key": str(family_key),
                        "requested_date": requested_date,
                        "refreshed": 0,
                        "unavailable": 0,
                        "failed": 1,
                        "legs": [],
                        "error": str(exc) or "Benchmark family holdings refresh failed.",
                    }

                refreshed_snapshot_ids = [
                    int(leg["snapshot_id"])
                    for leg in summary.get("legs", [])
                    if isinstance(leg, dict)
                    and leg.get("status") == "refreshed"
                    and leg.get("snapshot_id") is not None
                ]
                if refreshed_snapshot_ids:
                    try:
                        history_queue = await queue_snapshot_member_history(
                            db,
                            ctx.get("redis"),
                            refreshed_snapshot_ids,
                        )
                    except Exception as exc:  # noqa: BLE001 - retain bounded queue evidence.
                        history_queue = {
                            "status": "queue_error",
                            "snapshot_ids": refreshed_snapshot_ids,
                            "queued": 0,
                            "already_queued": 0,
                            "error": str(exc)[:500],
                        }
                else:
                    history_queue = {
                        "status": "no_snapshots",
                        "snapshot_ids": [],
                        "queued": 0,
                        "already_queued": 0,
                    }

                run = await db.get(BenchmarkFamilyHoldingsRefreshRun, run_id)
                if run is None:
                    return {"status": "missing", "run_id": run_id}
                run.completed_units += 1
                run.refreshed_count += int(summary.get("refreshed", 0))
                run.unavailable_count += int(summary.get("unavailable", 0))
                run.failed_count += int(summary.get("failed", 0))
                prior_units = list((run.progress or {}).get("units") or [])
                prior_units.append(
                    {
                        "family_key": str(family_key),
                        "requested_date": requested_date.isoformat(),
                        "refreshed": int(summary.get("refreshed", 0)),
                        "unavailable": int(summary.get("unavailable", 0)),
                        "failed": int(summary.get("failed", 0)),
                        "legs": summary.get("legs") or [],
                        "history_queue": history_queue,
                        "error": summary.get("error"),
                    }
                )
                run.progress = {
                    "status": "running",
                    "total_units": run.total_units,
                    "completed_units": run.completed_units,
                    "last_unit": {
                        "family_key": str(family_key),
                        "requested_date": requested_date.isoformat(),
                    },
                    "units": prior_units,
                }
                await db.commit()

        run = await db.get(BenchmarkFamilyHoldingsRefreshRun, run_id)
        if run is None:
            return {"status": "missing", "run_id": run_id}
        if run.cancel_requested:
            run.status = "canceled"
        else:
            run.status = "completed"
        run.finished_at = datetime.now(UTC)
        run.progress = {
            **(run.progress or {}),
            "status": run.status,
            "completed_units": run.completed_units,
        }
        await db.commit()
        return {
            "status": run.status,
            "run_id": run_id,
            "completed_units": run.completed_units,
            "refreshed": run.refreshed_count,
            "unavailable": run.unavailable_count,
            "failed": run.failed_count,
        }


async def task_refresh_scheduled_benchmark_family_holdings_unit(
    ctx: dict,
    family_key: str,
    requested_date_text: str,
    roles: list[str] | None = None,
):
    """Run one scheduled family/date unit and queue its canonical member history."""

    from datetime import date, datetime

    from app.database import AsyncSessionLocal
    from app.services.benchmark_family_history import queue_snapshot_member_history
    from app.services.etf_holdings_refresh import refresh_benchmark_family_holdings_for_date

    requested_date = date.fromisoformat(str(requested_date_text))
    async with AsyncSessionLocal() as db:
        try:
            async with db.begin_nested():
                summary = await refresh_benchmark_family_holdings_for_date(
                    db,
                    family_key=family_key,
                    requested_date=requested_date,
                    roles=roles,
                )
        except Exception as exc:  # noqa: BLE001 - retain bounded unit failure evidence.
            summary = {
                "family_key": family_key,
                "requested_date": requested_date,
                "roles": roles or [],
                "refreshed": 0,
                "unavailable": 0,
                "failed": 1,
                "legs": [],
                "error": str(exc) or "Scheduled benchmark family refresh failed.",
            }
        snapshot_ids = [
            int(leg["snapshot_id"])
            for leg in summary.get("legs", [])
            if isinstance(leg, dict)
            and leg.get("status") == "refreshed"
            and leg.get("snapshot_id") is not None
        ]
        history_queue = await queue_snapshot_member_history(
            db,
            ctx.get("redis"),
            snapshot_ids,
        )
        await db.commit()
        return {
            **summary,
            "requested_date": requested_date.isoformat(),
            "snapshot_ids": snapshot_ids,
            "history_queue": history_queue,
            "completed_at": datetime.now(UTC).isoformat(),
        }


async def task_run_screener(ctx: dict, screener_id: int):
    """ARQ task: run a screener by ID and persist results."""
    from app.database import AsyncSessionLocal
    from app.models.screener import ScreenerDefinition
    from app.services.screener_engine import queue_python_screener_run, run_screener

    async with AsyncSessionLocal() as db:
        screener = await db.get(ScreenerDefinition, screener_id)
        if screener is None:
            logger.warning(f"run_screener: screener {screener_id} not found")
            return
        if (
            isinstance(screener.conditions, dict)
            and screener.conditions.get("type") == "python_condition"
        ):
            result = await queue_python_screener_run(db, screener)
        else:
            result = await run_screener(db, screener)
        return {"matched": len(result.matched_ids), "duration_ms": result.duration_ms}


async def task_refresh_instrument_data(ctx: dict, instrument_id: int, timeframe: str):
    """ARQ task: refresh recent bars for one instrument/timeframe."""
    from datetime import datetime, timedelta

    from app.database import AsyncSessionLocal
    from app.models.instrument import Instrument
    from app.models.ohlcv import Timeframe
    from app.services.market_data import fetch_ohlcv

    async with AsyncSessionLocal() as db:
        instrument = await db.get(Instrument, instrument_id)
        if instrument is None:
            return
        tf = Timeframe(timeframe)
        start = datetime.now(UTC) - timedelta(days=7)
        bars = await fetch_ohlcv(db, instrument, tf, start, redis=ctx.get("redis"))
        return {"bars_fetched": len(bars)}


async def task_bootstrap_core_workstation(ctx: dict):
    """Queue fresh default/saved workstation inputs through durable preparation."""

    from app.tasks.data_tasks import enqueue_workstation_maintenance

    result = await enqueue_workstation_maintenance(ctx, include_discovered=False)
    logger.info(
        "Core workstation preparation queued: default=%d background=%d",
        result.get("default", 0),
        result.get("background", 0),
    )
    return result


# ── Scheduled tasks (cron) ───────────────────────────────────────────────────


async def scheduled_alert_check(ctx: dict):
    """Runs alert engine on a schedule via ARQ cron (alternative to APScheduler)."""
    from app.services.alert_engine import _run_async

    await _run_async()


async def scheduled_weekly_seed(ctx: dict):
    if not settings.INSTRUMENT_SYNC_SCHEDULE_ENABLED:
        logger.info("Instrument sync schedule disabled; skipping weekly seed")
        return {"skipped": True, "reason": "schedule disabled"}
    from app.tasks.instrument_sync_tasks import seed_universe_task

    return await seed_universe_task(ctx)


async def scheduled_daily_metadata_sync(ctx: dict):
    if not settings.INSTRUMENT_SYNC_SCHEDULE_ENABLED:
        logger.info("Instrument sync schedule disabled; skipping metadata sync")
        return {"skipped": True, "reason": "schedule disabled"}
    from app.tasks.instrument_sync_tasks import sync_instruments_task

    return await sync_instruments_task(ctx)


async def scheduled_identity_batch(ctx: dict):
    """Bounded batched OpenFIGI identity pass for discovered US listings."""
    from app.tasks.identity_batch_tasks import resolve_identity_batch_task

    return await resolve_identity_batch_task(ctx)


async def scheduled_instrument_duplicate_merge(ctx: dict):
    """Bounded, idempotent merge of provable duplicate instruments."""
    from app.tasks.instrument_dedup_tasks import merge_duplicate_instruments_task

    return await merge_duplicate_instruments_task(ctx)


async def scheduled_refresh_tracking_retention(ctx: dict):
    """Bounded, idempotent pruning of finished data-preparation tracking parents."""
    from app.tasks.instrument_dedup_tasks import prune_refresh_tracking_task

    return await prune_refresh_tracking_task(ctx)


async def scheduled_bar_observation_retention(ctx: dict):
    """Bounded, resumable pruning of redundant market_bar_observation rows."""
    from app.tasks.instrument_dedup_tasks import prune_bar_observations_task

    return await prune_bar_observations_task(ctx)


async def scheduled_alpaca_sip_d1_backfill(ctx: dict):
    """Bounded, resumable one-pass SIP re-fetch of stored Alpaca D1 history."""
    from app.tasks.instrument_dedup_tasks import backfill_alpaca_sip_d1_task

    return await backfill_alpaca_sip_d1_task(ctx)


async def scheduled_daily_id_bootstrap(ctx: dict):
    if not settings.INSTRUMENT_SYNC_SCHEDULE_ENABLED:
        logger.info("Instrument sync schedule disabled; skipping stable ID bootstrap")
        return {"skipped": True, "reason": "schedule disabled"}
    from app.tasks.instrument_sync_tasks import bootstrap_ids_task

    return await bootstrap_ids_task(ctx)


async def scheduled_daily_history_refresh(ctx: dict):
    """Enqueue whole-universe core D1 work when explicitly enabled.

    The deployed Docker worker must use the durable refresh queue rather than
    iterating through every instrument and making provider calls in one long
    cron invocation.  Lease/retry processing is handled by
    ``scheduled_refresh_queue_process`` below.
    """
    if not settings.MARKET_DATA_REFRESH_SCHEDULE_ENABLED:
        logger.info("Market-data refresh schedule disabled; skipping history refresh")
        return {"skipped": True, "reason": "schedule disabled"}
    from app.tasks.data_tasks import enqueue_core_refresh_jobs, refresh_drain_deadline

    # A first pass over the whole discovered universe outlasts the worker job
    # timeout; stop on the shared budget and let the quarter-hour ticks resume.
    return await enqueue_core_refresh_jobs(ctx, deadline=refresh_drain_deadline())


async def scheduled_refresh_queue_process(ctx: dict):
    """Re-evaluate due defaults, then process a bounded leased refresh batch."""

    if not settings.MARKET_DATA_REFRESH_SCHEDULE_ENABLED:
        logger.info("Market-data refresh schedule disabled; skipping queue process")
        return {"skipped": True, "reason": "schedule disabled"}
    from app.tasks.data_tasks import (
        enqueue_core_refresh_jobs,
        process_refresh_jobs,
        refresh_drain_deadline,
        top_up_refresh_drains,
    )

    # One budget covers planning and draining so the tick finishes inside the
    # worker job timeout and the drain can still schedule its continuation.
    deadline = refresh_drain_deadline()
    # Start parallel drains first so they work the backlog while this tick
    # plans. Advisory: this tick is the liveness backstop and must go on.
    try:
        await top_up_refresh_drains(ctx)
    except Exception:  # noqa: BLE001
        logger.exception("Refresh drain top-up failed; continuing the tick")
    # Re-running the existing planner here lets saved/default inputs discover
    # later publications without an open browser. Its parent key shares the
    # same observation bucket as history child dedupe, and normal coverage
    # assessment avoids provider calls for already complete closed sessions.
    try:
        await enqueue_core_refresh_jobs(ctx, deadline=deadline)
    except Exception:  # noqa: BLE001 - this tick is also the drain's liveness backstop
        # A planner defect must not stall the durable queue: work already
        # queued still drains, and the next tick plans again.
        logger.exception("Refresh planner failed; draining already-queued work")
    return await process_refresh_jobs(ctx, deadline=deadline)


async def task_process_refresh_jobs(ctx: dict):
    """Process a bounded durable batch for prompt user-driven preparation."""

    from app.tasks.data_tasks import process_refresh_jobs

    return await process_refresh_jobs(ctx)


async def scheduled_etf_holdings_refresh(ctx: dict):
    from app.tasks.etf_holdings_tasks import refresh_etf_holdings_task

    return await refresh_etf_holdings_task(ctx)


async def scheduled_etf_holdings_capability_canary(ctx: dict):
    from app.tasks.etf_holdings_tasks import etf_holdings_capability_canary_task

    return await etf_holdings_capability_canary_task(ctx)


async def scheduled_etf_holdings_sec_backfill(ctx: dict):
    from app.tasks.etf_holdings_tasks import backfill_sec_nport_holdings_task

    return await backfill_sec_nport_holdings_task(ctx)


async def scheduled_etf_holdings_classification_refresh(ctx: dict):
    from app.tasks.etf_holdings_tasks import reconcile_etf_holdings_classifications_task

    return await reconcile_etf_holdings_classifications_task(ctx)


async def scheduled_benchmark_family_holdings_refresh(ctx: dict):
    from app.tasks.etf_holdings_tasks import refresh_benchmark_family_holdings_task

    return await refresh_benchmark_family_holdings_task(ctx)


async def scheduled_core_workstation_bootstrap(ctx: dict):
    if not settings.CORE_WORKSTATION_BOOTSTRAP_ENABLED:
        logger.info("Core workstation bootstrap disabled; skipping")
        return {"skipped": True, "reason": "bootstrap disabled"}
    return await task_bootstrap_core_workstation(ctx)


async def scheduled_daily_provider_availability(ctx: dict):
    if (
        not settings.PROVIDER_AVAILABILITY_MONITOR_ENABLED
        or not settings.PROVIDER_AVAILABILITY_LIVE_ENABLED
    ):
        return {"status": "disabled"}
    from app.database import AsyncSessionLocal
    from app.services.provider_availability import run_availability_probes

    async with AsyncSessionLocal() as db:
        return await run_availability_probes(db, "daily_core", application_version=settings.APP_ENV)


async def scheduled_weekly_provider_availability(ctx: dict):
    if (
        not settings.PROVIDER_AVAILABILITY_MONITOR_ENABLED
        or not settings.PROVIDER_AVAILABILITY_LIVE_ENABLED
    ):
        return {"status": "disabled"}
    from app.database import AsyncSessionLocal
    from app.services.provider_availability import run_availability_probes

    async with AsyncSessionLocal() as db:
        return await run_availability_probes(
            db, "weekly_supported_sweep", application_version=settings.APP_ENV
        )


async def scheduled_options_refresh(ctx: dict):
    """Run the bounded daily options chain/quote refresh when enabled."""

    if not settings.OPTIONS_REFRESH_ENABLED:
        return {"skipped": True, "reason": "options refresh disabled"}
    from app.tasks.data_tasks import refresh_options_data_task

    return await refresh_options_data_task(ctx)


async def scheduled_tokenized_asset_refresh(ctx: dict):
    """Poll persisted tokenized products only when explicitly enabled."""

    if not settings.TOKENIZED_ASSET_REFRESH_ENABLED:
        return {"skipped": True, "reason": "tokenized refresh disabled"}
    from app.tasks.data_tasks import refresh_tokenized_asset_prices

    return await refresh_tokenized_asset_prices(ctx)


async def scheduled_tokenized_catalog_refresh(ctx: dict):
    """Discover tokenized listings only when the bounded catalog job is enabled."""

    if not settings.TOKENIZED_CATALOG_REFRESH_ENABLED:
        return {"skipped": True, "reason": "tokenized catalog refresh disabled"}
    from app.tasks.data_tasks import refresh_tokenized_asset_catalog

    return await refresh_tokenized_asset_catalog(ctx)


async def scheduled_tokenized_historical_refresh(ctx: dict):
    """Refresh tokenized aggregate candles only when explicitly enabled."""

    if not settings.TOKENIZED_HISTORICAL_REFRESH_ENABLED:
        return {"skipped": True, "reason": "tokenized historical refresh disabled"}
    from app.tasks.data_tasks import refresh_tokenized_historical_asset_prices

    return await refresh_tokenized_historical_asset_prices(ctx)


async def scheduled_tokenized_event_refresh(ctx: dict):
    """Persist tokenized corporate actions only when explicitly enabled."""

    if not settings.TOKENIZED_EVENT_REFRESH_ENABLED:
        return {"skipped": True, "reason": "tokenized event refresh disabled"}
    from app.tasks.data_tasks import refresh_tokenized_corporate_actions

    return await refresh_tokenized_corporate_actions(ctx)


async def scheduled_market_events_refresh(ctx: dict):
    """Persist a bounded forward market-event window when enabled."""

    if not settings.MARKET_EVENTS_REFRESH_ENABLED:
        logger.info("Market-events refresh disabled; skipping")
        return {"skipped": True, "reason": "market-events refresh disabled"}
    from app.tasks.data_tasks import refresh_market_events

    return await refresh_market_events(ctx)


async def scheduled_market_event_prelisting(ctx: dict):
    """Materialize future-listing candidates only when explicitly enabled."""

    if not settings.MARKET_EVENTS_PRELISTING_ENABLED:
        return {"skipped": True, "reason": "pre-listing materialization disabled"}
    from app.tasks.data_tasks import materialize_market_event_prelisting

    return await materialize_market_event_prelisting(ctx)


async def scheduled_edgar_ipo_universe_scan(ctx: dict):
    """Scan one durable issuer batch for SEC filing-driven IPO candidates."""

    if not settings.MARKET_EVENTS_EDGAR_UNIVERSE_SCAN_ENABLED:
        return {"skipped": True, "reason": "EDGAR issuer-universe scan disabled"}
    from app.tasks.data_tasks import refresh_edgar_ipo_pipeline_for_issuer_universe

    return await refresh_edgar_ipo_pipeline_for_issuer_universe(ctx)


async def scheduled_edgar_ipo_directory_scan(ctx: dict):
    """Scan one SEC ticker-association page when explicitly enabled."""

    if not settings.MARKET_EVENTS_EDGAR_DIRECTORY_SCAN_ENABLED:
        return {"skipped": True, "reason": "EDGAR SEC directory scan disabled"}
    from app.tasks.data_tasks import refresh_edgar_ipo_pipeline_for_sec_directory

    return await refresh_edgar_ipo_pipeline_for_sec_directory(ctx)


# The cron job only plans and enqueues one job per provider unit, but keep its
# generous budget: the in-process fallback (no Redis) runs every unit inline.
UNIVERSE_RECONCILIATION_TIMEOUT_SECONDS = 3600
# Each provider unit has its own budget (observed Alpaca/EDGAR passes take
# 1400-1700s each at production volume).
UNIVERSE_RECONCILIATION_UNIT_TIMEOUT_SECONDS = 7200
UNIVERSE_COVERAGE_TIMEOUT_SECONDS = 3600


async def task_reconcile_market_universe_unit(
    ctx: dict, units: list[list[str]], index: int, day: str
):
    """Reconcile unit ``index`` of the day's chained plan, then chain the next.

    Enqueued by the daily reconciliation cron as ``(units, index, day)``; the
    arguments must match ``data_tasks.reconcile_market_universe_unit``.
    """

    from app.tasks.data_tasks import reconcile_market_universe_unit

    return await reconcile_market_universe_unit(ctx, units, index, day)


async def task_record_core_daily_coverage(ctx: dict):
    """Record core D1 coverage (enqueued by the daily reconciliation cron)."""

    from app.tasks.data_tasks import record_core_daily_coverage_job

    return await record_core_daily_coverage_job(ctx)


async def scheduled_market_universe_reconciliation(ctx: dict):
    """Reconcile the market universe only when explicitly enabled."""

    if not settings.MARKET_UNIVERSE_RECONCILIATION_ENABLED:
        return {"skipped": True, "reason": "market-universe reconciliation disabled"}
    from app.tasks.data_tasks import reconcile_market_universe

    return await reconcile_market_universe(ctx)


async def scheduled_provider_account_usage_refresh(ctx: dict):
    """Refresh explicitly configured native account-usage endpoints daily."""

    if not settings.PROVIDER_ACCOUNT_USAGE_REFRESH_ENABLED:
        return {"skipped": True, "reason": "provider account-usage refresh disabled"}
    from app.tasks.data_tasks import refresh_provider_account_usage_snapshots

    return await refresh_provider_account_usage_snapshots(ctx)


async def worker_startup(ctx: dict):
    """Queue the first hydration without blocking worker readiness.

    Provider-backed history and holdings can each legitimately spend the configured
    timeout on a cold source. Running that whole sweep inside ARQ's startup hook
    leaves the worker unavailable (and causes restart loops) for the duration of
    the sweep. Queue one idempotent job instead; ARQ can then execute it through
    the normal worker lifecycle while accepting other work.
    """

    from app.services.instrument_sync import reap_stale_sync_runs_safely

    # Close instrument_sync_run rows left 'running' by a previous worker kill.
    await reap_stale_sync_runs_safely()

    if not settings.CORE_WORKSTATION_BOOTSTRAP_ENABLED:
        return
    redis = ctx.get("redis")
    if redis is None:
        logger.warning("Core workstation bootstrap could not be queued: Redis is unavailable")
        return
    job = await redis.enqueue_job(
        "task_bootstrap_core_workstation",
        # Bump this id when bootstrap semantics change so a completed result
        # from an older deployment cannot suppress the corrected planner pass.
        _job_id="core-workstation-bootstrap-startup-v5",
        _expires=3600,
    )
    logger.info("Queued core workstation bootstrap at worker startup: job=%s", job)


# ── Worker settings ───────────────────────────────────────────────────────────


def worker_max_jobs() -> int:
    """Return the configured arq job-slot count, clamped to a sane range."""

    return clamped_worker_max_jobs(settings.ARQ_WORKER_MAX_JOBS)


class WorkerSettings:
    # The installed ARQ/redis defaults use a one-second connect timeout. The
    # retained native validation worker has observed transient Redis connect
    # timeouts during otherwise healthy periods; allow a short bounded delay while
    # retaining ARQ's existing finite retry count and delay.
    redis_settings = replace(RedisSettings.from_dsn(settings.REDIS_URL), conn_timeout=5)
    functions = [
        task_bulk_fetch_instrument,
        task_refresh_benchmark_family_history,
        task_refresh_benchmark_family_holdings_run,
        task_refresh_scheduled_benchmark_family_holdings_unit,
        task_run_screener,
        task_refresh_instrument_data,
        task_process_refresh_jobs,
        task_bootstrap_core_workstation,
        scheduled_weekly_seed,
        scheduled_daily_metadata_sync,
        scheduled_daily_id_bootstrap,
        scheduled_instrument_duplicate_merge,
        scheduled_refresh_tracking_retention,
        scheduled_bar_observation_retention,
        scheduled_alpaca_sip_d1_backfill,
        scheduled_daily_history_refresh,
        scheduled_refresh_queue_process,
        scheduled_etf_holdings_refresh,
        scheduled_etf_holdings_capability_canary,
        scheduled_etf_holdings_sec_backfill,
        scheduled_etf_holdings_classification_refresh,
        scheduled_benchmark_family_holdings_refresh,
        scheduled_daily_provider_availability,
        scheduled_weekly_provider_availability,
        scheduled_tokenized_asset_refresh,
        scheduled_options_refresh,
        scheduled_tokenized_catalog_refresh,
        scheduled_tokenized_historical_refresh,
        scheduled_tokenized_event_refresh,
        scheduled_market_events_refresh,
        scheduled_edgar_ipo_universe_scan,
        scheduled_edgar_ipo_directory_scan,
        scheduled_market_event_prelisting,
        scheduled_market_universe_reconciliation,
        func(
            task_reconcile_market_universe_unit,
            name="reconcile_market_universe_unit",
            timeout=UNIVERSE_RECONCILIATION_UNIT_TIMEOUT_SECONDS,
        ),
        func(
            task_record_core_daily_coverage,
            name="record_core_daily_coverage_job",
            timeout=UNIVERSE_COVERAGE_TIMEOUT_SECONDS,
        ),
        scheduled_provider_account_usage_refresh,
    ]
    cron_jobs = (
        [
            cron(scheduled_weekly_seed, weekday=6, hour=2, minute=0),
            cron(scheduled_daily_metadata_sync, hour=3, minute=0),
            cron(scheduled_daily_id_bootstrap, hour=4, minute=0),
            cron(scheduled_daily_history_refresh, hour=5, minute=0),
            cron(scheduled_refresh_queue_process, minute={0, 15, 30, 45}),
            cron(scheduled_etf_holdings_refresh, weekday=6, hour=5, minute=0),
            cron(scheduled_etf_holdings_capability_canary, weekday=6, hour=5, minute=30),
            cron(scheduled_etf_holdings_sec_backfill, weekday=6, hour=6, minute=0),
            cron(scheduled_etf_holdings_classification_refresh, weekday=6, hour=7, minute=0),
            cron(scheduled_benchmark_family_holdings_refresh, weekday=6, hour=8, minute=0),
            cron(scheduled_core_workstation_bootstrap, hour=1, minute=0),
            cron(scheduled_daily_provider_availability, hour=2, minute=0),
            cron(scheduled_weekly_provider_availability, weekday=6, hour=3, minute=0),
            cron(scheduled_tokenized_asset_refresh, minute={0, 15, 30, 45}),
            cron(scheduled_tokenized_catalog_refresh, hour=6, minute=30),
            cron(scheduled_tokenized_historical_refresh, hour=7, minute=0),
            cron(scheduled_tokenized_event_refresh, minute={5, 20, 35, 50}),
            cron(scheduled_market_events_refresh, hour=1, minute=30),
            cron(scheduled_edgar_ipo_universe_scan, hour=1, minute=40),
            cron(scheduled_edgar_ipo_directory_scan, hour=1, minute=42),
            cron(scheduled_market_event_prelisting, hour=1, minute=45),
        ]
        if (
            settings.INSTRUMENT_SYNC_SCHEDULE_ENABLED
            or settings.MARKET_DATA_REFRESH_SCHEDULE_ENABLED
            or settings.ETF_HOLDINGS_REFRESH_ENABLED
            or settings.ETF_HOLDINGS_CAPABILITY_CANARY_ENABLED
            or settings.ETF_HOLDINGS_SEC_BACKFILL_ENABLED
            or settings.ETF_HOLDINGS_CLASSIFICATION_REFRESH_ENABLED
            or settings.BENCHMARK_FAMILY_HOLDINGS_REFRESH_ENABLED
            or settings.CORE_WORKSTATION_BOOTSTRAP_ENABLED
            or settings.PROVIDER_AVAILABILITY_MONITOR_ENABLED
            or settings.TOKENIZED_ASSET_REFRESH_ENABLED
            or settings.TOKENIZED_CATALOG_REFRESH_ENABLED
            or settings.TOKENIZED_HISTORICAL_REFRESH_ENABLED
            or settings.TOKENIZED_EVENT_REFRESH_ENABLED
            or settings.MARKET_EVENTS_REFRESH_ENABLED
            or settings.MARKET_EVENTS_EDGAR_UNIVERSE_SCAN_ENABLED
            or settings.MARKET_EVENTS_EDGAR_DIRECTORY_SCAN_ENABLED
            or settings.MARKET_EVENTS_PRELISTING_ENABLED
            or settings.MARKET_UNIVERSE_RECONCILIATION_ENABLED
            or settings.PROVIDER_ACCOUNT_USAGE_REFRESH_ENABLED
        )
        else []
    )
    if settings.MARKET_UNIVERSE_RECONCILIATION_ENABLED:
        # A cold reconciliation pages through every admitted discovery source
        # (Nasdaq Trader, CTA, FINRA OTC, SEC, Alpaca, crypto venues, ...);
        # the default 10-minute job budget would cut it off part-way.
        cron_jobs += (
            cron(
                scheduled_market_universe_reconciliation,
                hour=21,
                minute=0,
                timeout=UNIVERSE_RECONCILIATION_TIMEOUT_SECONDS,
            ),
        )
    if settings.INSTRUMENT_IDENTITY_BATCH_ENABLED:
        # Each pass stops at its own wall-time budget, well inside the cron
        # interval and the job timeout; quota admission paces the requests.
        cron_jobs += (
            cron(
                scheduled_identity_batch,
                minute=set(range(0, 60, 5)),
                timeout=max(60, int(settings.INSTRUMENT_IDENTITY_BATCH_MAX_SECONDS) + 120),
            ),
        )
    if settings.INSTRUMENT_DUPLICATE_MERGE_ENABLED:
        cron_jobs += (
            cron(
                scheduled_instrument_duplicate_merge,
                minute={7, 22, 37, 52},
                timeout=max(60, int(settings.INSTRUMENT_DUPLICATE_MERGE_MAX_SECONDS) + 120),
            ),
        )
    if settings.MARKET_REFRESH_TRACKING_RETENTION_ENABLED:
        # :11/:41 avoids the quarter-hour drain/planner ticks, the :05-step
        # identity batch and the :07-step duplicate merge.
        cron_jobs += (
            cron(
                scheduled_refresh_tracking_retention,
                minute={11, 41},
                timeout=max(
                    60, 3 * int(settings.MARKET_REFRESH_TRACKING_RETENTION_MAX_SECONDS) + 120
                ),
            ),
        )
    if settings.MARKET_BAR_OBSERVATION_RETENTION_ENABLED:
        cron_jobs += (
            cron(
                scheduled_bar_observation_retention,
                minute={26, 56},
                timeout=max(60, int(settings.MARKET_BAR_OBSERVATION_RETENTION_MAX_SECONDS) + 120),
            ),
        )
    if settings.ALPACA_SIP_D1_BACKFILL_ENABLED:
        # :17/:47 are clear of every other minute-level cron.
        cron_jobs += (
            cron(
                scheduled_alpaca_sip_d1_backfill,
                minute={17, 47},
                timeout=max(60, int(settings.ALPACA_SIP_D1_BACKFILL_MAX_SECONDS) + 180),
            ),
        )
    if settings.OPTIONS_REFRESH_ENABLED:
        # 14:45 UTC is after MarketData.app's 09:30 America/New_York credit
        # reset in both DST and standard time, and clear of the 22:00 core
        # equity planner, so options never compete with core D1 work.
        cron_jobs += (
            cron(
                scheduled_options_refresh,
                hour=14,
                minute=45,
                timeout=int(settings.OPTIONS_REFRESH_TIME_BUDGET_SECONDS) + 120,
            ),
        )
    if settings.PROVIDER_ACCOUNT_USAGE_REFRESH_ENABLED:
        # 15:00 UTC is after MarketData.app's documented 09:30 America/New_York
        # reset in both DST and standard-time periods. Other providers expose
        # their own reset in the native observation; this is only a daily poll
        # cadence, never a quota assumption.
        cron_jobs += (cron(scheduled_provider_account_usage_refresh, hour=15, minute=0),)
    on_startup = worker_startup
    max_jobs = worker_max_jobs()
    job_timeout = 600  # 10 minutes max per job
    keep_result = 3600  # keep results for 1 hour


def configure_worker_logging() -> None:
    """Route application and ARQ logs to the container's stderr.

    ``arq.run_worker`` installs no handlers, so without this the worker's
    provider, queue and database diagnostics were silently dropped and
    production failures (deadlocks, duplicate inserts, restarts) left no
    trace. Mirror the API process configuration.
    """

    logging.basicConfig(
        level=getattr(logging, str(settings.LOG_LEVEL).upper(), logging.INFO),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        force=True,
    )


if __name__ == "__main__":
    from arq import run_worker

    configure_worker_logging()
    run_worker(WorkerSettings)
