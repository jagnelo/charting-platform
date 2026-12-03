"""One-off, resumable re-fetch of stored Alpaca D1 history through the SIP feed.

Stored Alpaca daily bars were fetched from the IEX feed (about 1/30 of the
consolidated volume). Alpaca's free tier serves SIP history that ends at least
15 minutes ago, so this pass re-fetches each active US-equity instrument's full
D1 history through the normal provider runtime (quota ledger, usage settlement,
no-bypass) and upserts the bars the normal way
(``persist_price_history_bars`` with ``use_upsert=True``).

The Redis cursor (an instrument id) makes the pass resumable across cron runs;
a done marker stops it permanently after one full pass.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.models.data_source import DataSource
from app.models.instrument import Instrument
from app.models.listing import InstrumentListing
from app.models.market_data_foundation import MarketSeries
from app.models.ohlcv import OHLCVBar, Timeframe
from app.services.market_data import (
    _fetch_provider,
    persist_price_history_bars,
    provider_symbol_for_instrument,
)
from app.services.ohlcv_coverage import coverage_calendar_for_instrument
from app.services.provider_quota_coordinator import ProviderQuotaCoordinatorError
from app.services.provider_runtime import ProviderNoDataError

logger = logging.getLogger(__name__)

CURSOR_KEY = "backfill:alpaca_sip_d1:after_id"
DONE_KEY = "backfill:alpaca_sip_d1:done"
PROVIDER = "alpaca"


async def _candidate_ids(db: Any, source_id: int, after_id: int, limit: int) -> list[int]:
    stmt = (
        select(Instrument.id)
        .join(MarketSeries, MarketSeries.instrument_id == Instrument.id)
        .where(
            Instrument.id > after_id,
            Instrument.is_active.is_(True),
            MarketSeries.data_source_id == source_id,
            MarketSeries.timeframe == Timeframe.D1.value,
            MarketSeries.is_active.is_(True),
        )
        .group_by(Instrument.id)
        .order_by(Instrument.id)
        .limit(limit)
    )
    return [int(row) for row in (await db.execute(stmt)).scalars().all()]


async def backfill_alpaca_sip_d1(
    session_factory: Any,
    *,
    redis: Any,
    batch_size: int,
    max_seconds: float,
) -> dict:
    """Run one bounded slice of the pass; returns a summary dict."""

    summary: dict[str, Any] = {
        "processed": 0,
        "refetched_bars": 0,
        "skipped": 0,
        "failed": 0,
        "done": False,
        "stopped": None,
    }
    if redis is None:
        # Without a durable cursor the one-pass guarantee cannot hold.
        return {**summary, "skipped_run": True, "reason": "redis unavailable"}
    if await redis.get(DONE_KEY):
        return {**summary, "done": True, "skipped_run": True, "reason": "already complete"}
    after_id = int(await redis.get(CURSOR_KEY) or 0)
    deadline = time.monotonic() + max_seconds

    async with session_factory() as db:
        source_id = (
            await db.execute(select(DataSource.id).where(func.lower(DataSource.name) == PROVIDER))
        ).scalar_one_or_none()
        if source_id is None:
            await redis.set(DONE_KEY, datetime.now(UTC).isoformat())
            return {**summary, "done": True, "reason": "no alpaca data source"}
        ids = await _candidate_ids(db, source_id, after_id, max(1, batch_size))
        if not ids:
            await redis.set(DONE_KEY, datetime.now(UTC).isoformat())
            logger.info("Alpaca SIP D1 backfill complete (cursor %s)", after_id)
            return {**summary, "done": True}

        last_id = after_id
        for instrument_id in ids:
            if time.monotonic() >= deadline:
                summary["stopped"] = "max_seconds"
                break
            instrument = (
                await db.execute(
                    select(Instrument)
                    .where(Instrument.id == instrument_id)
                    .options(
                        selectinload(Instrument.listings).selectinload(InstrumentListing.exchange)
                    )
                )
            ).scalar_one_or_none()
            if instrument is None or coverage_calendar_for_instrument(instrument) != "XNYS":
                summary["skipped"] += 1
                last_id = instrument_id
                continue
            start = (
                await db.execute(
                    select(func.min(OHLCVBar.ts)).where(
                        OHLCVBar.instrument_id == instrument_id,
                        OHLCVBar.timeframe == Timeframe.D1,
                        OHLCVBar.data_source_id == source_id,
                        OHLCVBar.is_adjusted.is_(True),
                    )
                )
            ).scalar_one_or_none()
            if start is None:
                summary["skipped"] += 1
                last_id = instrument_id
                continue
            try:
                bars = await _fetch_provider(
                    db,
                    instrument,
                    Timeframe.D1,
                    start,
                    datetime.now(UTC),
                    True,
                    provider_name=PROVIDER,
                )
                await persist_price_history_bars(
                    db,
                    instrument,
                    data_source_id=source_id,
                    provider_symbol=provider_symbol_for_instrument(instrument, PROVIDER),
                    timeframe=Timeframe.D1,
                    adjusted=True,
                    bars=bars,
                    use_upsert=True,
                )
                await db.commit()
                summary["refetched_bars"] += len(bars)
                summary["processed"] += 1
                last_id = instrument_id
            except ProviderQuotaCoordinatorError as exc:
                # Capacity, not a data problem: keep the cursor before this
                # instrument and retry on the next cron tick.
                await db.rollback()
                summary["stopped"] = "quota"
                logger.info("Alpaca SIP D1 backfill paused by quota: %s", type(exc).__name__)
                break
            except ProviderNoDataError:
                await db.rollback()
                summary["skipped"] += 1
                last_id = instrument_id
            except Exception:  # noqa: BLE001 - one bad instrument must not stall the pass
                await db.rollback()
                summary["failed"] += 1
                last_id = instrument_id
                logger.warning(
                    "Alpaca SIP D1 backfill failed for instrument %s", instrument_id, exc_info=True
                )
        if last_id != after_id:
            await redis.set(CURSOR_KEY, str(last_id))
    logger.info("Alpaca SIP D1 backfill pass: %s", summary)
    return summary
