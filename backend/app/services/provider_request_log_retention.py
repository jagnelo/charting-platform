"""Bounded trimming of bulky PRICE_HISTORY ``provider_request_log`` payloads.

Rows (usage, quota and latency evidence) are kept. Only ``response_payloads``
of ``PRICE_HISTORY`` rows older than the window is cleared to NULL, which is the
column's empty value (payloads are only persisted when non-empty). ETF holdings
qualification reads ``ETF_HOLDINGS`` logs only, which are never touched.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import null, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.provider_runtime import ProviderCapability, ProviderRequestLog

logger = logging.getLogger(__name__)

CURSOR_KEY = "retention:price_payload:cursor"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


async def _load_cursor(redis: Any) -> tuple[datetime, int]:
    if redis is None:
        return _EPOCH, 0
    try:
        raw = await redis.get(CURSOR_KEY)
        if not raw:
            return _EPOCH, 0
        text = raw.decode() if isinstance(raw, bytes) else str(raw)
        ts, _, row_id = text.rpartition("|")
        parsed = datetime.fromisoformat(ts)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed, int(row_id)
    except Exception:  # cursor is an optimisation; restart from the beginning
        logger.warning("price payload retention cursor unreadable", exc_info=True)
        return _EPOCH, 0


async def _store_cursor(redis: Any, requested_at: datetime, row_id: int) -> None:
    if redis is None:
        return
    try:
        await redis.set(CURSOR_KEY, f"{requested_at.isoformat()}|{row_id}")
    except Exception:
        logger.warning("price payload retention cursor not saved", exc_info=True)


async def trim_price_history_payloads(
    session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]],
    *,
    retention_days: float,
    batch_size: int = 2000,
    max_seconds: float = 240.0,
    now: datetime | None = None,
    redis: Any = None,
) -> dict:
    """NULL old PRICE_HISTORY response payloads in bounded, resumable batches.

    Walks ``ix_provider_request_log_capability_requested`` forward from a
    persisted ``(requested_at, id)`` high-water mark (Redis, in-run fallback)
    so already-trimmed rows are never re-visited. ``retention_days <= 0``
    disables the pass.
    """

    if float(retention_days) <= 0:
        return {"skipped": True, "reason": "price payload trim disabled", "trimmed": 0}
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(days=float(retention_days))
    deadline = time.monotonic() + float(max_seconds)
    after_ts, after_id = await _load_cursor(redis)
    scanned = trimmed = batches = 0
    budget_exhausted = False
    while True:
        if time.monotonic() >= deadline:
            budget_exhausted = True
            break
        async with session_factory() as db:
            rows = (
                await db.execute(
                    select(ProviderRequestLog.id, ProviderRequestLog.requested_at)
                    .where(
                        ProviderRequestLog.capability == ProviderCapability.PRICE_HISTORY,
                        tuple_(ProviderRequestLog.requested_at, ProviderRequestLog.id)
                        > tuple_(after_ts, after_id),
                        ProviderRequestLog.requested_at < cutoff,
                    )
                    .order_by(ProviderRequestLog.requested_at, ProviderRequestLog.id)
                    .limit(int(batch_size))
                )
            ).all()
            if not rows:
                break
            result = await db.execute(
                update(ProviderRequestLog)
                .where(
                    ProviderRequestLog.id.in_([row.id for row in rows]),
                    ProviderRequestLog.response_payloads.is_not(None),
                )
                .values(response_payloads=null())
                .execution_options(synchronize_session=False)
            )
            await db.commit()
        batches += 1
        scanned += len(rows)
        trimmed += int(result.rowcount or 0)
        last = rows[-1]
        after_ts = last.requested_at
        if after_ts.tzinfo is None:
            after_ts = after_ts.replace(tzinfo=UTC)
        after_id = int(last.id)
        await _store_cursor(redis, after_ts, after_id)
        if len(rows) < int(batch_size):
            break
    return {
        "scanned": scanned,
        "trimmed": trimmed,
        "batches": batches,
        "budget_exhausted": budget_exhausted,
        "retention_days": float(retention_days),
    }
