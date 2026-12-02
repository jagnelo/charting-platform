"""Value-signature and reader behaviour for deduplicated bar observations."""

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

from app.services.market_data import _observation_value_signature
from app.services.ohlcv_coverage import reconcile_ohlcv_storage


def _values(**overrides):
    base = dict(
        open=100,
        high=102,
        low=99,
        close=101,
        volume=1000,
        vwap=None,
        adjustment_basis="raw",
        adjustment_version="legacy",
    )
    base.update(overrides)
    return base


def test_signature_ignores_float_vs_decimal_representation():
    stored = SimpleNamespace(**_values(close=Decimal("101.10000000"), volume=Decimal("1000.0000")))
    assert _observation_value_signature(stored) == _observation_value_signature(
        _values(close=101.1, volume=1000)
    )


def test_signature_distinguishes_revisions_and_nulls():
    base = _observation_value_signature(_values())
    assert base != _observation_value_signature(_values(close=101.00000001))
    assert base != _observation_value_signature(_values(volume=None))
    assert base != _observation_value_signature(_values(vwap=100.5))
    assert base != _observation_value_signature(_values(adjustment_version="v2"))
    assert base != _observation_value_signature(_values(adjustment_basis="adjusted"))


def test_reconcile_uses_latest_observation_regardless_of_order():
    ts = datetime(2026, 1, 2, tzinfo=UTC)

    def obs(id_, observed, close):
        return SimpleNamespace(
            id=id_,
            instrument_id=1,
            data_source_id=1,
            timeframe="D1",
            ts=ts,
            is_adjusted=True,
            observed_at=datetime(2026, 1, observed, tzinfo=UTC),
            open=100,
            high=102,
            low=99,
            close=close,
            volume=1000,
            vwap=None,
        )

    bar = SimpleNamespace(
        instrument_id=1,
        data_source_id=1,
        timeframe="D1",
        ts=ts,
        is_adjusted=True,
        is_derived=False,
        open=100,
        high=102,
        low=99,
        close=103,
        volume=1000,
        vwap=None,
    )
    old, new = obs(1, 3, 101), obs(2, 5, 103)
    for ordering in ([old, new], [new, old]):
        result = reconcile_ohlcv_storage([bar], ordering)
        assert result.status == "reconciled"
        assert result.matched_observation_count == 1
