"""Coverage checks read stored bar keys, not full rows.

One deep intraday range held as ORM rows cost ~234 MB of worker memory in
production (71k DIA M15 bars); a few concurrent preparation jobs exceeded the
worker's 2 GB cap. ``load_cached_bar_keys`` returns only the two columns the
coverage and default-series checks read, under the same series predicates as a
local-only ``fetch_ohlcv``.
"""

from datetime import UTC, datetime

import pytest

from app.models.ohlcv import OHLCVBar, Timeframe
from app.services import market_data
from app.services.provider_runtime import ProviderNoDataError
from tests.unit.conftest import AsyncSessionAdapter

START = datetime(2024, 1, 10, tzinfo=UTC)
END = datetime(2024, 4, 1, tzinfo=UTC)


@pytest.mark.asyncio
async def test_keys_match_a_local_only_read_without_loading_rows(db, instrument, ohlcv_bars):
    adapter = AsyncSessionAdapter(db)
    rows = await market_data._fetch_ohlcv_impl(
        adapter,
        instrument,
        Timeframe.D1,
        START,
        end=END,
        adjusted=True,
        allow_provider_fetch=False,
    )
    db.expunge_all()

    keys = await market_data.load_cached_bar_keys(
        adapter, instrument, Timeframe.D1, START, end=END, adjusted=True
    )

    assert rows
    assert [(key.ts, key.market_series_id) for key in keys] == [
        (row.ts, row.market_series_id) for row in rows
    ]
    assert all(isinstance(key, market_data.CachedBarKey) for key in keys)
    # Nothing was materialized as an ORM row by the key read.
    assert not [obj for obj in db.identity_map.values() if isinstance(obj, OHLCVBar)]


@pytest.mark.asyncio
async def test_unadjusted_and_out_of_range_bars_are_excluded(db, instrument, ohlcv_bars):
    keys = await market_data.load_cached_bar_keys(
        AsyncSessionAdapter(db), instrument, Timeframe.D1, START, end=END, adjusted=False
    )
    assert keys == []


@pytest.mark.asyncio
async def test_unregistered_source_provider_fails_like_fetch_ohlcv(db, instrument, ohlcv_bars):
    with pytest.raises(ProviderNoDataError):
        await market_data.load_cached_bar_keys(
            AsyncSessionAdapter(db),
            instrument,
            Timeframe.D1,
            START,
            end=END,
            source_provider="not-a-provider",
        )
