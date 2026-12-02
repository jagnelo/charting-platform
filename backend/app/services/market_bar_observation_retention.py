"""Bounded retention for redundant ``market_bar_observation`` rows.

``market_bar_observation`` is append-only evidence of what a provider returned
for a bar. ``observed_at`` is part of its unique key, so before the write-path
dedup every refresh re-inserted identical OHLCV (about 7 rows per bar key in
production). The writer now skips unchanged re-observations; this module
removes the historical redundancy.

A row is deleted only when ALL of these hold:

* it is older than the minimum age,
* a newer observation exists for the same bar key (the latest is always kept),
* the immediately preceding observation of the same key has identical
  open/high/low/close/volume/vwap/adjustment_basis/adjustment_version
  (the first row of every run of identical values is always kept).

Value revisions and first-seen evidence are therefore preserved. Work is keyset
paged by primary key; each batch is one short transaction and the per-row
lookups (successor / predecessor) are single index probes on
``uq_market_bar_observation`` (key columns, then ``observed_at``). No migration
or extra index is needed.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.provider_observation import MarketBarObservation as Obs

logger = logging.getLogger(__name__)

VALUE_COLUMNS = (
    "open",
    "high",
    "low",
    "close",
    "volume",
    "vwap",
    "adjustment_basis",
    "adjustment_version",
)
KEY_COLUMNS = ("instrument_id", "data_source_id", "timeframe", "ts", "is_adjusted", "scope_key")


def _same_key(left, right):
    return [getattr(left, name) == getattr(right, name) for name in KEY_COLUMNS]


def _redundant_ids_query(*, after_id: int, last_id: int, cutoff: datetime):
    candidate = aliased(Obs, name="c")
    newer = aliased(Obs, name="n")
    previous = aliased(Obs, name="p")
    prev_id = (
        select(previous.id)
        .where(*_same_key(previous, candidate), previous.observed_at < candidate.observed_at)
        .order_by(previous.observed_at.desc())
        .limit(1)
        .correlate(candidate)
        .scalar_subquery()
    )
    prev_row = aliased(Obs, name="pr")
    return select(candidate.id).where(
        candidate.id > after_id,
        candidate.id <= last_id,
        candidate.observed_at < cutoff,
        exists(
            select(newer.id)
            .where(*_same_key(newer, candidate), newer.observed_at > candidate.observed_at)
            .correlate(candidate)
        ),
        exists(
            select(prev_row.id)
            .where(
                prev_row.id == prev_id,
                *[
                    getattr(prev_row, name).is_not_distinct_from(getattr(candidate, name))
                    for name in VALUE_COLUMNS
                ],
            )
            .correlate(candidate)
        ),
    )


async def _prune_batch(
    db: AsyncSession, *, cutoff: datetime, after_id: int, batch_size: int
) -> tuple[int, int, int | None]:
    """Delete one id-range batch. Returns (scanned, deleted, last_scanned_id)."""

    id_window = (
        select(Obs.id).where(Obs.id > after_id).order_by(Obs.id).limit(batch_size).subquery()
    )
    scanned, last_id = (await db.execute(select(func.count(), func.max(id_window.c.id)))).one()
    if not scanned:
        return 0, 0, None
    result = await db.execute(
        delete(Obs)
        .where(
            Obs.id.in_(_redundant_ids_query(after_id=after_id, last_id=int(last_id), cutoff=cutoff))
        )
        .execution_options(synchronize_session=False)
    )
    return int(scanned), int(result.rowcount or 0), int(last_id)


async def prune_redundant_bar_observations(
    session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]],
    *,
    min_age_days: float,
    batch_size: int = 5000,
    max_seconds: float = 240.0,
    start_after_id: int = 0,
    now: datetime | None = None,
) -> dict:
    """Prune identical re-observations in short transactions within a time budget.

    Returns ``next_after_id`` (resume point; 0 once the whole table was scanned)
    so a scheduler can continue where the previous run stopped instead of
    re-scanning the already-clean prefix of a very large table.
    """

    current = now or datetime.now(UTC)
    cutoff = current - timedelta(days=float(min_age_days))
    deadline = time.monotonic() + float(max_seconds)
    scanned = deleted = batches = 0
    after_id = max(0, int(start_after_id))
    budget_exhausted = False
    completed_pass = False
    while True:
        if time.monotonic() >= deadline:
            budget_exhausted = True
            break
        async with session_factory() as db:
            batch_scanned, batch_deleted, last_id = await _prune_batch(
                db, cutoff=cutoff, after_id=after_id, batch_size=int(batch_size)
            )
            await db.commit()
        if last_id is None:
            completed_pass = True
            after_id = 0
            break
        batches += 1
        scanned += batch_scanned
        deleted += batch_deleted
        after_id = last_id
        if batch_scanned < int(batch_size):
            completed_pass = True
            after_id = 0
            break
    return {
        "scanned": scanned,
        "deleted": deleted,
        "batches": batches,
        "budget_exhausted": budget_exhausted,
        "completed_pass": completed_pass,
        "next_after_id": after_id,
        "min_age_days": float(min_age_days),
    }
