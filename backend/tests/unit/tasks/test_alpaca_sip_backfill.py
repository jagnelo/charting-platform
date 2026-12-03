"""Kill switch, cursor and one-pass guards of the Alpaca SIP D1 backfill cron."""

from __future__ import annotations

import pytest

from app.config import settings
from app.services.alpaca_sip_backfill import DONE_KEY, backfill_alpaca_sip_d1
from app.tasks.instrument_dedup_tasks import backfill_alpaca_sip_d1_task


class _Redis:
    def __init__(self, data=None):
        self.data = data or {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value):
        self.data[key] = value


@pytest.mark.asyncio
async def test_task_is_kill_switched(monkeypatch):
    monkeypatch.setattr(settings, "ALPACA_SIP_D1_BACKFILL_ENABLED", False)
    assert (await backfill_alpaca_sip_d1_task({}))["skipped"] is True


@pytest.mark.asyncio
async def test_task_skips_when_feed_is_not_sip(monkeypatch):
    monkeypatch.setattr(settings, "ALPACA_SIP_D1_BACKFILL_ENABLED", True)
    monkeypatch.setattr(settings, "ALPACA_DATA_FEED", "iex")
    assert (await backfill_alpaca_sip_d1_task({}))["reason"] == "alpaca data feed is not sip"


@pytest.mark.asyncio
async def test_no_redis_means_no_run():
    summary = await backfill_alpaca_sip_d1(None, redis=None, batch_size=5, max_seconds=1)
    assert summary["skipped_run"] is True


@pytest.mark.asyncio
async def test_done_marker_stops_permanently():
    redis = _Redis({DONE_KEY: "2026-12-03"})
    summary = await backfill_alpaca_sip_d1(None, redis=redis, batch_size=5, max_seconds=1)
    assert summary["done"] is True and summary["processed"] == 0
