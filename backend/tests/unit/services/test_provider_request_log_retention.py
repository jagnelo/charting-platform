from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models.provider_runtime import ProviderCapability, ProviderRequestLog
from app.services.provider_request_log_retention import CURSOR_KEY, trim_price_history_payloads
from tests.unit.conftest import AsyncSessionAdapter

NOW = datetime(2026, 12, 4, 12, tzinfo=UTC)
OLD = NOW - timedelta(days=5)
RECENT = NOW - timedelta(days=1)


def _log(capability, requested_at, payloads):
    return ProviderRequestLog(
        capability=capability,
        operation="op",
        operation_family="fam",
        requested_at=requested_at,
        response_payloads=payloads,
    )


def _factory(db):
    @asynccontextmanager
    async def factory():
        yield AsyncSessionAdapter(db)

    return factory


@pytest.mark.asyncio
async def test_trims_only_old_nonempty_price_history_payloads(db):
    ph, etf = ProviderCapability.PRICE_HISTORY, ProviderCapability.ETF_HOLDINGS
    rows = [
        _log(ph, OLD, [{"bars": [1]}]),
        _log(ph, OLD, [{"bars": [2]}]),
        _log(ph, OLD, [{"bars": [3]}]),
        _log(ph, OLD, []),
        _log(ph, OLD, None),
        _log(ph, RECENT, [{"bars": [4]}]),
        _log(etf, OLD, [{"holdings": [5]}]),
    ]
    db.add_all(rows)
    db.flush()
    ids = [r.id for r in rows]

    disabled = await trim_price_history_payloads(_factory(db), retention_days=0, now=NOW)
    assert disabled["skipped"]

    summary = await trim_price_history_payloads(
        _factory(db), retention_days=3, batch_size=2, now=NOW
    )
    assert summary["scanned"] == 5 and summary["trimmed"] == 5 and summary["batches"] == 3

    db.expire_all()
    got = {r.id: r.response_payloads for r in db.execute(select(ProviderRequestLog)).scalars()}
    assert [got[i] for i in ids[:3]] == [None, None, None]
    assert got[ids[5]] == [{"bars": [4]}]
    assert got[ids[6]] == [{"holdings": [5]}]
    assert len(got) == 7

    again = await trim_price_history_payloads(_factory(db), retention_days=3, now=NOW)
    assert again["trimmed"] == 0


class _FakeRedis:
    def __init__(self):
        self.data = {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value):
        self.data[key] = value


@pytest.mark.asyncio
async def test_cursor_advances_and_resumes_across_runs(db):
    ph = ProviderCapability.PRICE_HISTORY
    old = [_log(ph, NOW - timedelta(days=9, hours=i), [{"b": i}]) for i in range(4)]
    db.add_all(old)
    db.flush()
    redis = _FakeRedis()

    first = await trim_price_history_payloads(
        _factory(db), retention_days=3, batch_size=2, max_seconds=0.0, now=NOW, redis=redis
    )
    assert first["budget_exhausted"] and first["batches"] == 0
    assert CURSOR_KEY not in redis.data

    run = await trim_price_history_payloads(
        _factory(db), retention_days=3, batch_size=2, now=NOW, redis=redis
    )
    assert run["trimmed"] == 4 and run["scanned"] == 4
    newest = max(old, key=lambda r: (r.requested_at, r.id))
    assert redis.data[CURSOR_KEY].endswith(f"|{newest.id}")

    # A payload written behind the cursor is not re-visited; a newer old row is.
    behind = _log(ph, NOW - timedelta(days=30), [{"x": 1}])
    ahead = _log(ph, NOW - timedelta(days=4), [{"x": 2}])
    db.add_all([behind, ahead])
    db.flush()
    resumed = await trim_price_history_payloads(
        _factory(db), retention_days=3, now=NOW, redis=redis
    )
    assert resumed["scanned"] == 1 and resumed["trimmed"] == 1
    db.expire_all()
    assert db.get(ProviderRequestLog, behind.id).response_payloads == [{"x": 1}]
    assert db.get(ProviderRequestLog, ahead.id).response_payloads is None
