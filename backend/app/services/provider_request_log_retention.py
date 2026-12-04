"""Bounded trimming of bulky PRICE_HISTORY ``provider_request_log`` payloads.

Rows (usage, quota and latency evidence) are kept. Only ``response_payloads``
of ``PRICE_HISTORY`` rows older than the window is cleared to NULL, which is the
column's empty value (payloads are only persisted when non-empty). ETF holdings
qualification reads ``ETF_HOLDINGS`` logs only, which are never touched.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime, timedelta

from sqlalchemy import String, cast, null, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.provider_runtime import ProviderCapability, ProviderRequestLog


async def trim_price_history_payloads(
    session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]],
    *,
    retention_days: float,
    batch_size: int = 2000,
    max_seconds: float = 240.0,
    now: datetime | None = None,
) -> dict:
    """NULL old PRICE_HISTORY response payloads in bounded batches (0 disables)."""

    if float(retention_days) <= 0:
        return {"skipped": True, "reason": "price payload trim disabled", "trimmed": 0}
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(days=float(retention_days))
    deadline = time.monotonic() + float(max_seconds)
    trimmed = batches = 0
    budget_exhausted = False
    while True:
        if time.monotonic() >= deadline:
            budget_exhausted = True
            break
        async with session_factory() as db:
            predicate = (
                ProviderRequestLog.capability == ProviderCapability.PRICE_HISTORY,
                ProviderRequestLog.requested_at < cutoff,
                ProviderRequestLog.response_payloads.is_not(None),
                cast(ProviderRequestLog.response_payloads, String).not_in(["[]", "null"]),
            )
            ids = (
                (
                    await db.execute(
                        select(ProviderRequestLog.id)
                        .where(*predicate)
                        .order_by(ProviderRequestLog.id)
                        .limit(int(batch_size))
                    )
                )
                .scalars()
                .all()
            )
            if not ids:
                break
            result = await db.execute(
                update(ProviderRequestLog)
                .where(ProviderRequestLog.id.in_(ids), *predicate)
                .values(response_payloads=null())
                .execution_options(synchronize_session=False)
            )
            await db.commit()
        batches += 1
        trimmed += int(result.rowcount or 0)
        if len(ids) < int(batch_size):
            break
    return {
        "trimmed": trimmed,
        "batches": batches,
        "budget_exhausted": budget_exhausted,
        "retention_days": float(retention_days),
    }
