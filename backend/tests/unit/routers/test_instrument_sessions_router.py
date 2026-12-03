from __future__ import annotations

import asyncio

from app.models.asset_class import AssetClass, InstrumentType
from app.models.instrument import Instrument
from app.services.exchange_catalog import upsert_instrument_listing
from tests.unit.conftest import AsyncSessionAdapter

URL = "/api/v1/instruments/{id}/sessions"


async def _list(db, instrument, exchange_code):
    await upsert_instrument_listing(
        AsyncSessionAdapter(db),
        instrument,
        instrument.symbol,
        exchange_code=exchange_code,
        is_primary=True,
    )
    db.flush()
    db.refresh(instrument)


def test_us_equity_sessions_with_overnight(client, auth_headers, db, instrument):
    asyncio.run(_list(db, instrument, "NASDAQ"))
    response = client.get(
        URL.format(id=instrument.id),
        params={"start": "2026-12-07T00:00:00Z", "end": "2026-12-07T23:00:00Z"},
        headers=auth_headers,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["timezone"] == "America/New_York"
    assert body["calendar"] == "XNYS"
    assert [(s["trade_date"], s["session_code"]) for s in body["sessions"]] == [
        ("2026-12-07", "overnight"),
        ("2026-12-07", "pre"),
        ("2026-12-07", "regular"),
        ("2026-12-07", "post"),
    ]
    assert body["sessions"][0]["opens_at"] == "2026-12-07T02:00:00Z"
    assert body["sessions"][2]["closes_at"] == "2026-12-07T21:00:00Z"


def test_nyse_main_has_no_overnight(client, auth_headers, db, instrument):
    asyncio.run(_list(db, instrument, "NYSE"))
    body = client.get(
        URL.format(id=instrument.id),
        params={"start": "2026-12-07T00:00:00Z", "end": "2026-12-07T23:00:00Z"},
        headers=auth_headers,
    ).json()
    assert [s["session_code"] for s in body["sessions"]] == ["pre", "regular", "post"]


def test_crypto_usd_returns_empty_sessions_and_null_calendar(client, auth_headers, db):
    crypto = AssetClass(name="Cryptocurrency", description="x")
    db.add(crypto)
    db.flush()
    kind = InstrumentType(name="Crypto Spot", asset_class_id=crypto.id)
    db.add(kind)
    db.flush()
    btc = Instrument(
        symbol="BTC-USD", name="Bitcoin", currency="USD", instrument_type_id=kind.id, is_active=True
    )
    db.add(btc)
    db.flush()
    response = client.get(
        URL.format(id=btc.id),
        params={"start": "2026-12-07T00:00:00Z", "end": "2026-12-08T00:00:00Z"},
        headers=auth_headers,
    )
    assert response.status_code == 200
    assert response.json() == {"timezone": None, "calendar": None, "sessions": []}


def test_range_cap_auth_and_missing_instrument(client, auth_headers, instrument):
    params = {"start": "2026-01-01T00:00:00Z", "end": "2026-06-01T00:00:00Z"}
    assert client.get(URL.format(id=instrument.id), params=params).status_code == 401
    assert (
        client.get(URL.format(id=instrument.id), params=params, headers=auth_headers).status_code
        == 422
    )
    inverted = {"start": "2026-02-01T00:00:00Z", "end": "2026-01-01T00:00:00Z"}
    assert (
        client.get(URL.format(id=instrument.id), params=inverted, headers=auth_headers).status_code
        == 422
    )
    ok = {"start": "2026-01-01T00:00:00Z", "end": "2026-04-30T00:00:00Z"}  # 119 days
    assert (
        client.get(URL.format(id=instrument.id), params=ok, headers=auth_headers).status_code == 200
    )
    assert client.get(URL.format(id=999999), params=ok, headers=auth_headers).status_code == 404
