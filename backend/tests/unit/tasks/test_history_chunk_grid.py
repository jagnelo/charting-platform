"""Older-history continuations walk a fixed grid, so successive chains coalesce.

Maintenance re-requests each deepest history range every 15 minutes. Each
continuation window used to start ``bars`` slots before an end that followed
the request's ``now``, so every request walked its own chain of windows
shifted by 15 minutes. In production DIA M15 alone ran 96 chains and over a
thousand chunk jobs a day re-fetching the same history.
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.config import settings
from app.models.market_data_foundation import MarketRefreshJob
from app.models.ohlcv import TIMEFRAME_SECONDS, Timeframe
from app.tasks import data_tasks
from app.tasks.data_tasks import _history_chunk_grid_start
from tests.unit.conftest import AsyncSessionAdapter


@pytest.mark.parametrize(
    ("timeframe", "end", "bars", "expected"),
    [
        (
            Timeframe.M15,
            datetime(2024, 3, 5, 13, 7, tzinfo=UTC),
            4,
            datetime(2024, 3, 5, 13, tzinfo=UTC),
        ),
        (
            Timeframe.H1,
            datetime(2024, 3, 5, 13, 7, tzinfo=UTC),
            24,
            datetime(2024, 3, 5, tzinfo=UTC),
        ),
        (Timeframe.D1, datetime(1970, 1, 12, 5, tzinfo=UTC), 10, datetime(1970, 1, 11, tzinfo=UTC)),
        (Timeframe.W1, datetime(1970, 1, 21, tzinfo=UTC), 2, datetime(1970, 1, 19, tzinfo=UTC)),
        (Timeframe.MN, datetime(2024, 11, 20, tzinfo=UTC), 12, datetime(2024, 1, 1, tzinfo=UTC)),
        (Timeframe.Y1, datetime(2027, 6, 1, tzinfo=UTC), 10, datetime(2020, 1, 1, tzinfo=UTC)),
    ],
)
def test_grid_cell_start_per_timeframe(timeframe, end, bars, expected):
    assert _history_chunk_grid_start(end, timeframe, bars) == expected


@pytest.mark.parametrize("timeframe", [Timeframe.M15, Timeframe.H1, Timeframe.D1])
def test_grid_cells_hold_their_end_and_never_exceed_the_bar_budget(timeframe):
    bars = 5000
    end = datetime(2023, 9, 24, 18, 14, 59, 999945, tzinfo=UTC)
    for step in range(200):
        moment = end - timedelta(minutes=15 * step)
        start = _history_chunk_grid_start(moment, timeframe, bars)
        assert start <= moment
        assert moment - start < timedelta(seconds=TIMEFRAME_SECONDS[timeframe] * bars)
        # Any instant inside one cell maps to that same cell start.
        assert _history_chunk_grid_start(start, timeframe, bars) == start


async def _walk_chain(db, instrument, head_end, links, *, full_start):
    """Enqueue ``links`` continuations behind a head ending at ``head_end``."""

    preparation = {
        "dataset": "history",
        "adjusted": True,
        "range_mode": "deepest_admitted",
        "source_provider": "alpaca",
        "parent_refs": [],
    }
    head_start = head_end - timedelta(days=21)
    job = MarketRefreshJob(
        request_key=f"prep-history:head-{head_end.isoformat()}",
        capability="price_history",
        instrument_id=instrument.id,
        timeframe=Timeframe.M15.value,
        start_at=None,
        end_at=head_end,
        priority=100,
        status="leased",
        attempts=1,
        next_attempt_at=head_end,
        metadata_payload={"data_preparation_child": dict(preparation)},
    )
    db.add(job)
    db.flush()
    windows = []
    chunk_start = head_start
    for _ in range(links):
        next_id = await data_tasks._enqueue_older_history_chunk(
            AsyncSessionAdapter(db),
            job=job,
            instrument=instrument,
            timeframe=Timeframe.M15,
            preparation=preparation,
            chunk_start=chunk_start,
            full_start=full_start,
            full_end=head_end,
        )
        job = db.get(MarketRefreshJob, next_id)
        windows.append((job.start_at, job.end_at, job.request_key))
        chunk_start = (
            job.start_at.replace(tzinfo=UTC) if job.start_at.tzinfo is None else job.start_at
        )
    return windows


@pytest.mark.asyncio
async def test_chains_fifteen_minutes_apart_share_windows_after_the_first_link(
    db, instrument, monkeypatch
):
    monkeypatch.setattr(settings, "PROVIDER_ON_DEMAND_MAX_REQUESTED_BARS", 2000)
    full_start = datetime(2016, 1, 1, tzinfo=UTC)
    first_end = datetime(2026, 12, 8, 23, 45, tzinfo=UTC)

    first = await _walk_chain(db, instrument, first_end, 4, full_start=full_start)
    second = await _walk_chain(
        db, instrument, first_end + timedelta(minutes=15), 4, full_start=full_start
    )

    # The first link closes the gap to each head and differs; every later link
    # is the same job.
    assert first[0][2] != second[0][2]
    assert [window[2] for window in first[1:]] == [window[2] for window in second[1:]]
    chunk_jobs = (
        db.execute(
            select(MarketRefreshJob).where(
                MarketRefreshJob.instrument_id == instrument.id,
                MarketRefreshJob.start_at.is_not(None),
            )
        )
        .scalars()
        .all()
    )
    assert len(chunk_jobs) == 5

    # Windows stay contiguous: each link ends just before the newer one starts.
    for newer, older in zip(first, first[1:], strict=False):
        assert older[1] + timedelta(microseconds=1) == newer[0]
