"""Scheduled maintenance task: merge provable duplicate instruments."""

from __future__ import annotations

import logging

from app.config import settings
from app.database import AsyncSessionLocal
from app.services.instrument_dedup import merge_duplicate_instruments

logger = logging.getLogger(__name__)


async def merge_duplicate_instruments_task(ctx: dict | None = None) -> dict:
    if not settings.INSTRUMENT_DUPLICATE_MERGE_ENABLED:
        return {"skipped": True, "reason": "duplicate instrument merge disabled"}
    summary = await merge_duplicate_instruments(
        AsyncSessionLocal,
        max_pairs=int(settings.INSTRUMENT_DUPLICATE_MERGE_MAX_PAIRS),
        max_seconds=float(settings.INSTRUMENT_DUPLICATE_MERGE_MAX_SECONDS),
        evidence=str(settings.INSTRUMENT_DUPLICATE_MERGE_EVIDENCE).split(","),
    )
    if summary["merged"] or summary["failed"] or summary["skipped"]:
        logger.info("duplicate instrument merge pass: %s", summary)
    return summary


async def prune_refresh_tracking_task(ctx: dict | None = None) -> dict:
    """Bounded, idempotent retention: tracking parents, completed jobs, price payloads."""

    from app.services.market_refresh_retention import (
        prune_completed_refresh_jobs,
        prune_finished_tracking_parents,
    )
    from app.services.provider_request_log_retention import trim_price_history_payloads

    if settings.MARKET_REFRESH_TRACKING_RETENTION_ENABLED:
        summary = await prune_finished_tracking_parents(
            AsyncSessionLocal,
            retention_days=float(settings.MARKET_REFRESH_TRACKING_RETENTION_DAYS),
            batch_size=int(settings.MARKET_REFRESH_TRACKING_RETENTION_BATCH_SIZE),
            max_seconds=float(settings.MARKET_REFRESH_TRACKING_RETENTION_MAX_SECONDS),
        )
        if summary["deleted"]:
            logger.info("refresh tracking retention pass: %s", summary)
    else:
        summary = {"skipped": True, "reason": "tracking retention disabled"}
    for key, runner, kwargs in (
        (
            "completed_jobs",
            prune_completed_refresh_jobs,
            {
                "retention_days": float(settings.MARKET_REFRESH_COMPLETED_RETENTION_DAYS),
                "batch_size": int(settings.MARKET_REFRESH_TRACKING_RETENTION_BATCH_SIZE),
            },
        ),
        (
            "price_payloads",
            trim_price_history_payloads,
            {
                "retention_days": float(settings.PROVIDER_REQUEST_LOG_PRICE_PAYLOAD_RETENTION_DAYS),
                "redis": (ctx or {}).get("redis"),
            },
        ),
    ):
        try:
            summary[key] = await runner(
                AsyncSessionLocal,
                max_seconds=float(settings.MARKET_REFRESH_TRACKING_RETENTION_MAX_SECONDS),
                **kwargs,
            )
            if summary[key].get("deleted") or summary[key].get("trimmed"):
                logger.info("retention pass %s: %s", key, summary[key])
        except Exception:
            logger.exception("retention pass %s failed", key)
            summary[key] = {"error": True}
    return summary


_BAR_OBSERVATION_CURSOR_KEY = "retention:market_bar_observation:after_id"


async def prune_bar_observations_task(ctx: dict | None = None) -> dict:
    """Prune redundant market_bar_observation rows (bounded, resumable)."""

    from app.services.market_bar_observation_retention import prune_redundant_bar_observations

    if not settings.MARKET_BAR_OBSERVATION_RETENTION_ENABLED:
        return {"skipped": True, "reason": "bar observation retention disabled"}
    redis = (ctx or {}).get("redis")
    start_after_id = 0
    if redis is not None:
        try:
            raw = await redis.get(_BAR_OBSERVATION_CURSOR_KEY)
            start_after_id = int(raw or 0)
        except Exception:  # cursor is an optimisation; restart from the beginning
            logger.warning("bar observation retention cursor unreadable", exc_info=True)
    summary = await prune_redundant_bar_observations(
        AsyncSessionLocal,
        min_age_days=float(settings.MARKET_BAR_OBSERVATION_RETENTION_MIN_AGE_DAYS),
        batch_size=int(settings.MARKET_BAR_OBSERVATION_RETENTION_BATCH_SIZE),
        max_seconds=float(settings.MARKET_BAR_OBSERVATION_RETENTION_MAX_SECONDS),
        start_after_id=start_after_id,
    )
    if redis is not None:
        try:
            await redis.set(_BAR_OBSERVATION_CURSOR_KEY, str(summary["next_after_id"]))
        except Exception:
            logger.warning("bar observation retention cursor not saved", exc_info=True)
    if summary["deleted"]:
        logger.info("bar observation retention pass: %s", summary)
    return summary


async def backfill_alpaca_sip_d1_task(ctx: dict | None = None) -> dict:
    """Re-fetch stored Alpaca D1 history via SIP (bounded, resumable, one pass)."""

    from app.services.alpaca_sip_backfill import backfill_alpaca_sip_d1

    if not settings.ALPACA_SIP_D1_BACKFILL_ENABLED:
        return {"skipped": True, "reason": "alpaca sip d1 backfill disabled"}
    if str(settings.ALPACA_DATA_FEED).lower() != "sip":
        return {"skipped": True, "reason": "alpaca data feed is not sip"}
    return await backfill_alpaca_sip_d1(
        AsyncSessionLocal,
        redis=(ctx or {}).get("redis"),
        batch_size=int(settings.ALPACA_SIP_D1_BACKFILL_BATCH_SIZE),
        max_seconds=float(settings.ALPACA_SIP_D1_BACKFILL_MAX_SECONDS),
    )
