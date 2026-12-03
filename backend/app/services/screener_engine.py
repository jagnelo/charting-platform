"""
Screener evaluation engine.

Takes a ScreenerDefinition and evaluates its condition tree against
every instrument in the defined universe, returning matching instruments
and their computed indicator values at evaluation time.

Indicator results are cached in the `indicator_cache` table so subsequent
runs only need to compute bars added since the last cache entry.
"""

import hashlib
import json
import logging
import time
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta

import numpy as np
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.lib.time_utils import wire_datetime
from app.models.alert_firing_event import AlertFiringEvent
from app.models.basket import Basket, BasketMember
from app.models.indicator_cache import IndicatorCache
from app.models.instrument import EquityDetail, Instrument
from app.models.ohlcv import OHLCVBar, Timeframe
from app.models.research import CodeVersion, ResearchRun
from app.models.screener import ScreenerDefinition, ScreenerResult
from app.models.screener_alert import ScreenerAlert
from app.models.watchlist import Watchlist, WatchlistItem
from app.services.evaluator_preflight import EvaluatorCoverageItem, preflight_ohlcv
from app.services.indicators import (
    OHLCVSeries,
    compute_indicator,
    normalize_indicator_params,
    required_bars_for_indicator,
)
from app.services.ohlcv_coverage import coverage_calendar_for_instrument
from app.services.research_jobs import collect_research_result, enqueue_research_run
from app.services.us_equity_sessions import trade_date_for

GRACE_PERIOD_DAYS = 7

logger = logging.getLogger(__name__)

SCREENER_LOOKBACK_BARS = 300


# ── Helpers ───────────────────────────────────────────────────────────────────


def _params_hash(indicator_type: str, params: dict) -> str:
    params = normalize_indicator_params(indicator_type, params)
    canonical = json.dumps({"type": indicator_type, "params": params}, sort_keys=True)
    return hashlib.md5(canonical.encode()).hexdigest()


async def _load_bars(db: AsyncSession, instrument_id: int, timeframe: Timeframe) -> OHLCVSeries:
    stmt = (
        select(OHLCVBar)
        .where(OHLCVBar.instrument_id == instrument_id, OHLCVBar.timeframe == timeframe)
        .order_by(OHLCVBar.ts.desc())
        .limit(SCREENER_LOOKBACK_BARS)
    )
    bars = list((await db.execute(stmt)).scalars().all())
    bars.reverse()
    return OHLCVSeries.from_orm_bars(bars)


def _required_condition_timeframes(
    condition: dict | None,
    primary_timeframe: Timeframe,
) -> set[Timeframe]:
    """Return every local OHLCV timeframe a screener condition can consume.

    Screeners evaluate a primary timeframe, while a small set of condition
    types intentionally references a canonical daily or weekly series.  The
    dependency walk is pure so the caller can load each required series once
    before entering the per-instrument evaluation loop.
    """

    required = {primary_timeframe}
    if not isinstance(condition, dict):
        return required

    for child in condition.get("conditions", []) or []:
        if isinstance(child, dict):
            required.update(_required_condition_timeframes(child, primary_timeframe))

    condition_type = condition.get("type")
    if condition_type in {
        "performance",
    }:
        required.add(Timeframe.D1)
    if condition_type in {
        "week52_new_high",
        "week52_new_low",
        "pct_from_52w_high",
        "pct_from_52w_low",
    }:
        required.add(Timeframe.W1)
    return required


def _required_condition_bars(
    condition: dict | None,
    primary_timeframe: Timeframe,
) -> dict[Timeframe, int]:
    """Return the readiness floor for every timeframe a condition consumes.

    This mirrors the screener evaluator's actual dependency contract.  It is
    intentionally a conservative minimum: indicator implementations still
    decide whether their latest values are finite, while the shared preflight
    blocks obviously under-sized snapshots before evaluation begins.
    """

    required = {primary_timeframe: 2}
    if not isinstance(condition, dict):
        return required

    for child in condition.get("conditions", []) or []:
        if not isinstance(child, dict):
            continue
        for timeframe, minimum in _required_condition_bars(child, primary_timeframe).items():
            required[timeframe] = max(required.get(timeframe, 0), minimum)

    condition_type = condition.get("type")
    if condition_type in {"indicator_threshold", "price_indicator"}:
        indicator_type = condition.get("indicator")
        if isinstance(indicator_type, str):
            required[primary_timeframe] = max(
                required[primary_timeframe],
                required_bars_for_indicator(indicator_type, condition.get("params", {})),
            )
    elif condition_type == "indicator_cross":
        for key in ("indicator_a", "indicator_b"):
            definition = condition.get(key)
            if not isinstance(definition, dict) or not isinstance(definition.get("type"), str):
                continue
            required[primary_timeframe] = max(
                required[primary_timeframe],
                required_bars_for_indicator(definition["type"], definition.get("params", {})),
            )
    elif condition_type == "price_change":
        try:
            lookback = max(1, int(condition.get("lookback_bars", 1)))
        except (TypeError, ValueError):
            lookback = 1
        required[primary_timeframe] = max(required[primary_timeframe], lookback + 1)
    elif condition_type == "performance":
        required[Timeframe.D1] = max(required.get(Timeframe.D1, 0), 2)
    elif condition_type in {
        "week52_new_high",
        "week52_new_low",
        "pct_from_52w_high",
        "pct_from_52w_low",
    }:
        required[Timeframe.W1] = max(required.get(Timeframe.W1, 0), 2)

    return required


def _coverage_missing_message(
    missing_timeframes: list[Timeframe],
    primary_timeframe: Timeframe,
) -> str:
    """Keep the legacy primary-timeframe message while naming extra gaps."""

    if missing_timeframes == [primary_timeframe]:
        return "Fewer than two canonical local bars are available for this timeframe."
    return (
        "Fewer than two canonical local bars are available for the required "
        f"timeframe(s): {', '.join(tf.value for tf in missing_timeframes)}."
    )


async def _load_bars_by_instrument(
    db: AsyncSession,
    instrument_ids: list[int],
    timeframes: set[Timeframe],
) -> dict[int, dict[Timeframe, OHLCVSeries]]:
    """Load each required instrument/timeframe snapshot in one indexed query."""

    grouped, _raw = await _load_bars_and_rows_by_instrument(db, instrument_ids, timeframes)
    return grouped


async def _load_bars_and_rows_by_instrument(
    db: AsyncSession,
    instrument_ids: list[int],
    timeframes: set[Timeframe],
) -> tuple[
    dict[int, dict[Timeframe, OHLCVSeries]],
    dict[int, dict[Timeframe, list[OHLCVBar]]],
]:
    """Load evaluator snapshots once, retaining raw rows for shared preflight."""

    if not instrument_ids or not timeframes:
        return {}, {}

    ranked = (
        select(
            OHLCVBar.id.label("bar_id"),
            func.row_number()
            .over(
                partition_by=(OHLCVBar.instrument_id, OHLCVBar.timeframe),
                order_by=OHLCVBar.ts.desc(),
            )
            .label("bar_rank"),
        )
        .where(
            OHLCVBar.instrument_id.in_(instrument_ids),
            OHLCVBar.timeframe.in_(timeframes),
        )
        .subquery()
    )
    rows = (
        (
            await db.execute(
                select(OHLCVBar)
                .join(ranked, OHLCVBar.id == ranked.c.bar_id)
                .where(ranked.c.bar_rank <= SCREENER_LOOKBACK_BARS)
                .order_by(OHLCVBar.instrument_id, OHLCVBar.timeframe, OHLCVBar.ts)
            )
        )
        .scalars()
        .all()
    )

    grouped: dict[int, dict[Timeframe, list[OHLCVBar]]] = {}
    for row in rows:
        grouped.setdefault(row.instrument_id, {}).setdefault(row.timeframe, []).append(row)
    series = {
        instrument_id: {
            timeframe: OHLCVSeries.from_orm_bars(bars) for timeframe, bars in timeframe_rows.items()
        }
        for instrument_id, timeframe_rows in grouped.items()
    }
    return series, grouped


async def _preflight_screener_coverage(
    db: AsyncSession,
    screener: ScreenerDefinition,
    instrument_ids: list[int],
    required_timeframes: set[Timeframe],
    raw_bars_by_instrument: dict[int, dict[Timeframe, list[OHLCVBar]]],
) -> tuple[
    dict[int, dict[Timeframe, EvaluatorCoverageItem]],
    dict[str, dict[str, int | str]],
]:
    """Apply the shared local-coverage contract to one screener snapshot."""

    required_bars = _required_condition_bars(screener.conditions, screener.timeframe)
    items_by_instrument: dict[int, dict[Timeframe, EvaluatorCoverageItem]] = {
        instrument_id: {} for instrument_id in instrument_ids
    }
    summary: dict[str, dict[str, int | str]] = {}

    for timeframe in sorted(required_timeframes, key=lambda value: value.value):
        preflight = await preflight_ohlcv(
            db,
            evaluator=f"screener:{screener.id}",
            instrument_ids=instrument_ids,
            timeframe=timeframe,
            date_from=None,
            date_to=None,
            mode="historical",
            queue_repairs=False,
            cached_bars={
                instrument_id: raw_bars_by_instrument.get(instrument_id, {}).get(timeframe, [])
                for instrument_id in instrument_ids
            },
            minimum_bars=required_bars.get(timeframe, 2),
        )
        for item in preflight.items:
            items_by_instrument.setdefault(item.instrument_id, {})[timeframe] = item
        summary[timeframe.value] = {
            "status": preflight.status,
            "required_bars": required_bars.get(timeframe, 2),
            "ready_count": len(preflight.ready_instrument_ids),
            "universe_count": len(instrument_ids),
        }
    return items_by_instrument, summary


def _screener_coverage_message(
    item: EvaluatorCoverageItem | None,
    required_bars: int,
    missing_timeframes: list[Timeframe],
    primary_timeframe: Timeframe,
) -> str:
    """Preserve the legacy cold-snapshot message while exposing richer gaps."""

    bar_count = int(getattr(item, "bar_count", 0))
    if bar_count < required_bars:
        if required_bars == 2:
            return _coverage_missing_message(missing_timeframes, primary_timeframe)
        return (
            f"Only {bar_count} canonical local bars are available; at least "
            f"{required_bars} are required by this screener."
        )
    explanation = getattr(item, "explanation", None)
    return str(explanation or _coverage_missing_message(missing_timeframes, primary_timeframe))


async def _get_cached_indicator(
    db: AsyncSession,
    instrument_id: int,
    timeframe: Timeframe,
    indicator_type: str,
    params: dict,
) -> dict[str, list] | None:
    """Return cached series dict {key: [float|None, ...]} or None if no valid cache."""
    phash = _params_hash(indicator_type, params)
    result = await db.execute(
        select(IndicatorCache).where(
            IndicatorCache.instrument_id == instrument_id,
            IndicatorCache.timeframe == timeframe.value,
            IndicatorCache.indicator_type == indicator_type,
            IndicatorCache.params_hash == phash,
        )
    )
    entry = result.scalar_one_or_none()
    if entry is None:
        return None
    # Check if cache is still fresh: is last_ts within 2 bar periods of now?
    # If not, caller should recompute (the fresh bars will be appended).
    return json.loads(entry.series_json)


async def _save_indicator_cache(
    db: AsyncSession,
    instrument_id: int,
    timeframe: Timeframe,
    indicator_type: str,
    params: dict,
    series: dict[str, list],
    last_ts: datetime | None,
) -> None:
    phash = _params_hash(indicator_type, params)
    await db.execute(
        pg_insert(IndicatorCache)
        .values(
            instrument_id=instrument_id,
            timeframe=timeframe.value,
            indicator_type=indicator_type,
            params_hash=phash,
            params_json=json.dumps(params, sort_keys=True),
            computed_at=datetime.now(UTC),
            last_ts=last_ts,
            series_json=json.dumps(series),
        )
        .on_conflict_do_update(
            constraint="uq_indicator_cache_key",
            set_={
                "computed_at": datetime.now(UTC),
                "last_ts": last_ts,
                "series_json": json.dumps(series),
            },
        )
    )


async def _flush_indicator_cache(db: AsyncSession) -> dict[str, str] | None:
    """Commit indicator-cache writes without hiding a failed transaction.

    A cache write is an optimization: a failed flush must not discard the
    canonical scan results already evaluated in memory.  The previous stream
    path swallowed commit errors, leaving the session in a failed transaction
    state and giving the caller no indication that cache persistence failed.
    Roll back explicitly, log the bounded failure, and let the stream expose a
    structured warning while continuing to evaluate the canonical data.
    """
    try:
        await db.commit()
    except Exception:
        logger.warning(
            "Screener indicator-cache commit failed; continuing without cache", exc_info=True
        )
        try:
            await db.rollback()
        except Exception:
            logger.error("Screener indicator-cache rollback failed", exc_info=True)
        return {
            "code": "indicator_cache_persistence_failed",
            "message": "Indicator cache updates could not be persisted; results use canonical local data.",
        }
    return None


def _series_to_cacheable(result: dict[str, np.ndarray]) -> dict[str, list]:
    """Convert numpy arrays to JSON-serialisable lists (NaN → None)."""
    out = {}
    for key, arr in result.items():
        out[key] = [None if np.isnan(v) else float(v) for v in arr]
    return out


def _pick_indicator_output(
    result: dict[str, np.ndarray],
    preferred: str | None,
) -> tuple[str | None, np.ndarray | None]:
    """Select a declared output; never guess when a result is ambiguous."""

    if preferred:
        return (preferred, result[preferred]) if preferred in result else (None, None)
    if len(result) == 1:
        key = next(iter(result))
        return key, result[key]
    return None, None


def _indicator_output_warning(
    indicator_type: str,
    preferred: str,
    result: dict[str, np.ndarray],
) -> dict[str, str]:
    options = ", ".join(result.keys()) or "none"
    if preferred:
        return {
            "code": "invalid_indicator_output",
            "message": (
                f"Indicator {indicator_type!r} output {preferred!r} is unavailable; "
                f"choose one of: {options}."
            ),
        }
    return {
        "code": "explicit_indicator_output_required",
        "message": (
            f"Indicator {indicator_type!r} returns multiple outputs; choose one of: {options}."
        ),
    }


async def _compute_indicator_cached(
    db: AsyncSession,
    instrument_id: int,
    timeframe: Timeframe,
    indicator_type: str,
    params: dict,
    data: OHLCVSeries,
) -> dict[str, np.ndarray]:
    """Compute an indicator, using the DB cache when available."""
    cached = await _get_cached_indicator(db, instrument_id, timeframe, indicator_type, params)
    if cached is not None:
        # Reconstruct numpy arrays from cache
        return {
            k: np.array([np.nan if v is None else v for v in vals], dtype=np.float64)
            for k, vals in cached.items()
        }

    # Cache miss — compute fresh
    result = compute_indicator(indicator_type, data, params)
    last_ts = (
        datetime.fromtimestamp(int(data.timestamps[-1]), tz=UTC)
        if len(data.timestamps) > 0
        else None
    )
    cacheable = _series_to_cacheable(result)
    try:
        await _save_indicator_cache(
            db, instrument_id, timeframe, indicator_type, params, cacheable, last_ts
        )
    except Exception as e:
        logger.warning(f"Failed to save indicator cache for {instrument_id}: {e}")

    return result


# ── Universe loading ──────────────────────────────────────────────────────────


async def _resolve_universe_members(
    db: AsyncSession, screener: ScreenerDefinition
) -> tuple[list[int], str | None]:
    """Resolve one saved screener universe without widening invalid scopes."""

    if screener.universe_type == "custom":
        if not screener.universe_instrument_ids:
            return [], "empty_custom_universe"
        stmt = select(Instrument.id).where(
            Instrument.id.in_(screener.universe_instrument_ids),
            Instrument.is_active.is_(True),
            Instrument.is_synthetic.is_(False),
        )
        ids = list((await db.execute(stmt)).scalars().all())
        return ids, None if ids else "empty_custom_universe"

    if screener.universe_type == "watchlist":
        if not screener.universe_watchlist_id:
            return [], "watchlist_unavailable"
        wl = (
            await db.execute(
                select(Watchlist).where(
                    Watchlist.id == screener.universe_watchlist_id,
                    Watchlist.user_id == screener.user_id,
                )
            )
        ).scalar_one_or_none()
        if wl is None:
            return [], "watchlist_unavailable"
        items_result = await db.execute(
            select(WatchlistItem.instrument_id)
            .join(Instrument, Instrument.id == WatchlistItem.instrument_id)
            .where(
                WatchlistItem.watchlist_id == wl.id,
                Instrument.is_active.is_(True),
                Instrument.is_synthetic.is_(False),
            )
        )
        ids = list(items_result.scalars().all())
        return ids, None if ids else "empty_watchlist"

    if screener.universe_type == "basket":
        if not screener.universe_basket_id:
            return [], "basket_unavailable"
        basket = (
            await db.execute(
                select(Basket).where(
                    Basket.id == screener.universe_basket_id,
                    (Basket.user_id == screener.user_id) | (Basket.is_system_managed.is_(True)),
                )
            )
        ).scalar_one_or_none()
        if basket is None:
            return [], "basket_unavailable"
        items_result = await db.execute(
            select(BasketMember.instrument_id)
            .join(Instrument, Instrument.id == BasketMember.instrument_id)
            .where(
                BasketMember.basket_id == basket.id,
                Instrument.is_active.is_(True),
                Instrument.is_synthetic.is_(False),
            )
            .order_by(BasketMember.position.asc())
        )
        ids = list(items_result.scalars().all())
        return ids, None if ids else "empty_basket"

    if screener.universe_type == "asset_class":
        if not screener.universe_asset_class_id:
            return [], "asset_class_unavailable"
        from app.models.asset_class import InstrumentType

        stmt = (
            select(Instrument.id)
            .join(InstrumentType)
            .where(
                InstrumentType.asset_class_id == screener.universe_asset_class_id,
                Instrument.is_active.is_(True),
                Instrument.is_synthetic.is_(False),
            )
        )
        ids = list((await db.execute(stmt)).scalars().all())
        return ids, None if ids else "empty_asset_class"

    if screener.universe_type == "all":
        stmt = select(Instrument.id).where(
            Instrument.is_active.is_(True),
            Instrument.is_synthetic.is_(False),  # synthetics are excluded from screeners
        )
        ids = list((await db.execute(stmt)).scalars().all())
        return ids, None if ids else "empty_all_universe"

    return [], "unsupported_universe_type"


async def _get_universe(db: AsyncSession, screener: ScreenerDefinition) -> list[int]:
    ids, _reason = await _resolve_universe_members(db, screener)
    return ids


# ── Calendar-aware price-change period lookback ───────────────────────────────


def _period_start(period: str, *, trade_date_calendar: bool = False) -> datetime:
    """Return the UTC start datetime for a named price-change period.

    With ``trade_date_calendar`` (US equities) "today" is the trade date, which
    rolls at 20:00 ET, so Sunday evening already belongs to Monday's periods.
    Crypto/FX keep the UTC date.
    """
    now = datetime.now(UTC)
    today = trade_date_for(now) if trade_date_calendar else now.date()
    if period == "1D":
        return datetime(today.year, today.month, today.day, tzinfo=UTC) - timedelta(days=1)
    if period == "1W":
        return now - timedelta(weeks=1)
    if period == "1M":
        month = today.month - 1 or 12
        year = today.year - (1 if today.month == 1 else 0)
        d = date(year, month, min(today.day, 28))
        return datetime(d.year, d.month, d.day, tzinfo=UTC)
    if period == "3M":
        month = today.month - 3
        year = today.year
        if month <= 0:
            month += 12
            year -= 1
        d = date(year, month, min(today.day, 28))
        return datetime(d.year, d.month, d.day, tzinfo=UTC)
    if period == "6M":
        month = today.month - 6
        year = today.year
        if month <= 0:
            month += 12
            year -= 1
        d = date(year, month, min(today.day, 28))
        return datetime(d.year, d.month, d.day, tzinfo=UTC)
    if period == "MTD":
        return datetime(today.year, today.month, 1, tzinfo=UTC)
    if period == "QTD":
        # Start of current quarter: Q1=Jan, Q2=Apr, Q3=Jul, Q4=Oct
        q_start_month = ((today.month - 1) // 3) * 3 + 1
        return datetime(today.year, q_start_month, 1, tzinfo=UTC)
    if period == "YTD":
        return datetime(today.year, 1, 1, tzinfo=UTC)
    if period == "1Y":
        return datetime(today.year - 1, today.month, today.day, tzinfo=UTC)
    # Fallback: 1 day
    return now - timedelta(days=1)


# ── Condition evaluator ───────────────────────────────────────────────────────


async def _evaluate_condition(
    condition: dict,
    data: OHLCVSeries,
    instrument: Instrument,
    timeframe: Timeframe,
    db: AsyncSession,
    *,
    series_by_timeframe: dict[Timeframe, OHLCVSeries] | None = None,
) -> tuple[bool, dict]:
    """
    Recursively evaluate a condition node against a single instrument's data.
    Returns (matched: bool, computed_values: dict).
    """
    computed: dict[str, float] = {}

    ctype = condition.get("type")

    # ── Logical groups ───────────────────────────────────────────────────────
    if "operator" in condition and "conditions" in condition:
        op = condition["operator"].upper()
        sub_conditions = condition["conditions"]
        sub_results = [
            await _evaluate_condition(
                c,
                data,
                instrument,
                timeframe,
                db,
                series_by_timeframe=series_by_timeframe,
            )
            for c in sub_conditions
        ]
        all_computed: dict = {}
        for _, vals in sub_results:
            all_computed.update(vals)
        booleans = [r for r, _ in sub_results]
        if op == "AND":
            return all(booleans), all_computed
        if op == "OR":
            return any(booleans), all_computed
        if op == "NOT":
            return not booleans[0], all_computed
        return False, all_computed

    # ── Fundamental filter ───────────────────────────────────────────────────
    if ctype == "fundamental_filter":
        field = condition.get("field")
        op = condition.get("op", "eq")
        value = condition.get("value")

        eq: EquityDetail | None = instrument.equity_detail
        if eq is None:
            return False, computed

        actual = getattr(eq, field, None) if field else None
        if actual is None:
            return False, computed

        computed[f"fundamental_{field}"] = actual

        # String comparison (sector, industry, country, exchange_mic)
        if isinstance(actual, str):
            if op == "eq":
                return actual.lower() == str(value).lower(), computed
            if op == "contains":
                return str(value).lower() in actual.lower(), computed
            return False, computed

        # Numeric comparison (market_cap, employees)
        try:
            numeric = float(actual)
            threshold = float(value)
            return _compare(numeric, op, threshold), computed
        except (TypeError, ValueError):
            return False, computed

    # ── Indicator vs fixed threshold ─────────────────────────────────────────
    if ctype == "indicator_threshold":
        ind_type = condition["indicator"]
        ind_params = condition.get("params", {})
        output = str(condition.get("output") or "")
        op = condition["op"]
        threshold = float(condition["value"])

        result = await _compute_indicator_cached(
            db, instrument.id, timeframe, ind_type, ind_params, data
        )
        key, series = _pick_indicator_output(result, output)
        if key is None or series is None:
            return False, {"_warning": _indicator_output_warning(ind_type, output, result)}
        val = None
        for v in reversed(series):
            if not np.isnan(v):
                val = float(v)
                break
        computed[f"{ind_type}_{key}"] = val
        if val is None:
            return False, computed
        return _compare(val, op, threshold), computed

    # ── Indicator vs indicator ───────────────────────────────────────────────
    if ctype == "indicator_cross":
        a = condition["indicator_a"]
        b = condition["indicator_b"]
        op = condition["op"]

        res_a = await _compute_indicator_cached(
            db, instrument.id, timeframe, a["type"], a.get("params", {}), data
        )
        res_b = await _compute_indicator_cached(
            db, instrument.id, timeframe, b["type"], b.get("params", {}), data
        )
        key_a, arr_a = _pick_indicator_output(res_a, str(a.get("output") or ""))
        key_b, arr_b = _pick_indicator_output(res_b, str(b.get("output") or ""))
        if key_a is None or arr_a is None:
            return False, {
                "_warning": _indicator_output_warning(a["type"], str(a.get("output") or ""), res_a)
            }
        if key_b is None or arr_b is None:
            return False, {
                "_warning": _indicator_output_warning(b["type"], str(b.get("output") or ""), res_b)
            }

        n = min(len(arr_a), len(arr_b))
        if n < 2:
            return False, computed

        cur_a, cur_b = arr_a[n - 1], arr_b[n - 1]
        prev_a, prev_b = arr_a[n - 2], arr_b[n - 2]
        computed[f"{a['type']}_latest"] = float(cur_a) if not np.isnan(cur_a) else None
        computed[f"{b['type']}_latest"] = float(cur_b) if not np.isnan(cur_b) else None

        if any(np.isnan(v) for v in [cur_a, cur_b, prev_a, prev_b]):
            return False, computed

        if op == "crosses_above":
            return (prev_a <= prev_b) and (cur_a > cur_b), computed
        if op == "crosses_below":
            return (prev_a >= prev_b) and (cur_a < cur_b), computed
        if op == "gt":
            return cur_a > cur_b, computed
        if op == "lt":
            return cur_a < cur_b, computed

    if ctype == "price_indicator":
        field = condition.get("field", "close")
        ind_type = condition["indicator"]
        ind_params = condition.get("params", {})
        output = str(condition.get("output") or "")
        op = condition["op"]

        field_map = {
            "open": data.opens,
            "high": data.highs,
            "low": data.lows,
            "close": data.closes,
            "volume": data.volumes,
        }
        price_series = field_map.get(field, data.closes)
        if len(price_series) < 2:
            return False, computed

        result = await _compute_indicator_cached(
            db, instrument.id, timeframe, ind_type, ind_params, data
        )
        key, indicator_series = _pick_indicator_output(result, output)
        if key is None or indicator_series is None:
            return False, {"_warning": _indicator_output_warning(ind_type, output, result)}
        n = min(len(price_series), len(indicator_series))
        if n < 2:
            return False, computed

        cur_price = float(price_series[n - 1])
        prev_price = float(price_series[n - 2])
        cur_indicator = indicator_series[n - 1]
        prev_indicator = indicator_series[n - 2]
        computed[field] = cur_price
        computed[f"{ind_type}_{key}"] = (
            float(cur_indicator) if not np.isnan(cur_indicator) else None
        )

        if np.isnan(cur_indicator):
            return False, computed
        if op in {"crosses_above", "crosses_below"} and np.isnan(prev_indicator):
            return False, computed
        if op == "crosses_above":
            return (prev_price <= prev_indicator) and (cur_price > cur_indicator), computed
        if op == "crosses_below":
            return (prev_price >= prev_indicator) and (cur_price < cur_indicator), computed
        return _compare(cur_price, op, float(cur_indicator)), computed

    # ── Price threshold ──────────────────────────────────────────────────────
    if ctype == "price_threshold":
        field = condition.get("field", "close")
        op = condition["op"]
        value = float(condition["value"])

        field_map = {
            "open": data.opens,
            "high": data.highs,
            "low": data.lows,
            "close": data.closes,
            "volume": data.volumes,
        }
        arr = field_map.get(field, data.closes)
        if len(arr) == 0:
            return False, computed
        val = float(arr[-1])
        computed[field] = val
        return _compare(val, op, value), computed

    # ── Price % change over named calendar period ────────────────────────────
    if ctype == "price_change_period":
        period = condition.get("period", "1D")
        op = condition["op"]
        value = float(condition["value"])

        if len(data.closes) < 2 or len(data.timestamps) < 2:
            return False, computed

        period_start_ts = _period_start(
            period, trade_date_calendar=coverage_calendar_for_instrument(instrument) == "XNYS"
        ).timestamp()
        # Find the first bar at or after the period start
        ref_idx = None
        for i, ts in enumerate(data.timestamps):
            if ts >= period_start_ts:
                ref_idx = i
                break
        if ref_idx is None or ref_idx == len(data.closes) - 1:
            return False, computed

        ref = float(data.closes[ref_idx])
        cur = float(data.closes[-1])
        change = (cur - ref) / ref if ref != 0 else 0.0
        computed["price_change"] = change
        return _compare(change, op, value), computed

    # ── Price % change over N bars (legacy) ──────────────────────────────────
    if ctype == "price_change":
        lookback = int(condition.get("lookback_bars", 1))
        op = condition["op"]
        value = float(condition["value"])

        if len(data.closes) < lookback + 1:
            return False, computed
        ref = data.closes[-(lookback + 1)]
        cur = data.closes[-1]
        change = (cur - ref) / ref if ref != 0 else 0
        computed["price_change"] = change
        return _compare(change, op, value), computed

    # ── Performance over calendar period (always uses D1 bars) ───────────────
    if ctype == "performance":
        period = condition.get("period", "1D")
        op = condition["op"]
        value = float(condition["value"])

        # Load D1 bars if we're not already on D1
        if timeframe == Timeframe.D1:
            d1_data = data
        elif series_by_timeframe is not None:
            d1_data = series_by_timeframe.get(Timeframe.D1, OHLCVSeries.from_orm_bars([]))
        else:
            d1_data = await _load_bars(db, instrument.id, Timeframe.D1)

        if len(d1_data.closes) < 2 or len(d1_data.timestamps) < 2:
            return False, computed

        period_start_ts = _period_start(
            period, trade_date_calendar=coverage_calendar_for_instrument(instrument) == "XNYS"
        ).timestamp()
        ref_idx = None
        for i, ts in enumerate(d1_data.timestamps):
            if ts >= period_start_ts:
                ref_idx = i
                break
        if ref_idx is None or ref_idx == len(d1_data.closes) - 1:
            return False, computed

        ref = float(d1_data.closes[ref_idx])
        cur = float(d1_data.closes[-1])
        change = (cur - ref) / ref if ref != 0 else 0.0
        computed["performance"] = change
        return _compare(change, op, value), computed

    # ── 52-week new high / new low (uses W1 bars regardless of screener TF) ──
    if ctype in ("week52_new_high", "week52_new_low"):
        if timeframe == Timeframe.W1:
            w1_data = data
        elif series_by_timeframe is not None:
            w1_data = series_by_timeframe.get(Timeframe.W1, OHLCVSeries.from_orm_bars([]))
        else:
            w1_data = await _load_bars(db, instrument.id, Timeframe.W1)

        if len(w1_data.closes) < 2:
            return False, computed

        closes_52 = w1_data.closes[-52:] if len(w1_data.closes) >= 52 else w1_data.closes
        cur = float(w1_data.closes[-1])

        if ctype == "week52_new_high":
            high_52 = float(np.max(closes_52[:-1])) if len(closes_52) > 1 else cur
            result_val = 1.0 if cur >= high_52 else 0.0
            computed["week52_new_high"] = result_val
            return cur >= high_52, computed
        else:
            low_52 = float(np.min(closes_52[:-1])) if len(closes_52) > 1 else cur
            result_val = 1.0 if cur <= low_52 else 0.0
            computed["week52_new_low"] = result_val
            return cur <= low_52, computed

    # ── % distance from 52-week high / low ───────────────────────────────────
    if ctype in ("pct_from_52w_high", "pct_from_52w_low"):
        op = condition["op"]
        value = float(condition["value"])

        if timeframe == Timeframe.W1:
            w1_data = data
        elif series_by_timeframe is not None:
            w1_data = series_by_timeframe.get(Timeframe.W1, OHLCVSeries.from_orm_bars([]))
        else:
            w1_data = await _load_bars(db, instrument.id, Timeframe.W1)

        if len(w1_data.closes) < 2:
            return False, computed

        closes_52 = w1_data.closes[-52:] if len(w1_data.closes) >= 52 else w1_data.closes
        cur = float(w1_data.closes[-1])

        if ctype == "pct_from_52w_high":
            high_52 = float(np.max(closes_52))
            pct = (high_52 - cur) / high_52 if high_52 != 0 else 0.0
            computed["pct_from_52w_high"] = pct
            return _compare(pct, op, value), computed
        else:
            low_52 = float(np.min(closes_52))
            pct = (cur - low_52) / low_52 if low_52 != 0 else 0.0
            computed["pct_from_52w_low"] = pct
            return _compare(pct, op, value), computed

    # ── Stats filter (market_cap, pe_ratio, beta, avg_volume_30d, etc.) ──────
    if ctype == "stats_filter":
        field = condition.get("field")
        op = condition.get("op", "gt")
        value = condition.get("value")

        stats = instrument.stats
        if stats is None or field is None:
            return False, computed

        actual = getattr(stats, field, None)
        if actual is None:
            return False, computed

        try:
            numeric = float(actual)
            threshold = float(value)
            computed[f"stats_{field}"] = numeric
            return _compare(numeric, op, threshold), computed
        except (TypeError, ValueError):
            return False, computed

    logger.warning(f"Unknown screener condition type: {ctype}")
    return False, computed


def _compare(val: float, op: str, threshold: float) -> bool:
    ops = {
        "gt": val > threshold,
        "lt": val < threshold,
        "gte": val >= threshold,
        "lte": val <= threshold,
        "eq": abs(val - threshold) < 1e-9,
    }
    return ops.get(op, False)


# ── Main entry point ──────────────────────────────────────────────────────────


async def queue_python_screener_run(
    db: AsyncSession,
    screener: ScreenerDefinition,
) -> ScreenerResult:
    """Queue a Python-condition screener without executing user code in-process."""
    condition = screener.conditions if isinstance(screener.conditions, dict) else {}
    code_version_id = condition.get("code_version_id")
    if condition.get("type") != "python_condition" or not isinstance(code_version_id, int):
        raise ValueError("Screener does not reference an immutable Python condition version")

    version = (
        await db.execute(select(CodeVersion).where(CodeVersion.id == code_version_id))
    ).scalar_one_or_none()
    if version is None or version.output_contract != "boolean":
        raise ValueError("Python screener condition version is unavailable or not Boolean")
    output_adapter = condition.get("output_adapter")

    from app.routers.research import _materialize_declared_dataset

    instrument_ids = await _get_universe(db, screener)
    instruments = (
        (await db.execute(select(Instrument).where(Instrument.id.in_(instrument_ids))))
        .scalars()
        .all()
    )
    symbols = [instrument.symbol for instrument in instruments]
    manifest = await _materialize_declared_dataset(
        db,
        {},
        {"symbols": symbols, "timeframe": screener.timeframe.value, "session": "regular"},
        lookback=version.lookback,
    )
    run = ResearchRun(
        user_id=screener.user_id,
        code_version_id=version.id,
        run_config={
            "symbols": symbols,
            "screener_id": screener.id,
            "timeframe": screener.timeframe.value,
            "output_contract": "boolean",
            "output_name": condition.get("output_name"),
            "output_adapter": output_adapter,
            "series_target": (
                condition.get("series_target")
                if isinstance(condition.get("series_target"), dict)
                else None
            ),
            "condition_tree": (
                condition.get("condition_tree")
                if isinstance(condition.get("condition_tree"), dict)
                else None
            ),
        },
        dataset_manifest=manifest,
    )
    run.code_version = version
    db.add(run)
    await db.flush()
    enqueue_research_run(run)

    result = ScreenerResult(
        screener_id=screener.id,
        run_at=datetime.now(UTC),
        duration_ms=None,
        matched_ids=[],
        result_data={"_python_research_run_id": run.id, "_status": "queued"},
        error=None,
    )
    db.add(result)
    await db.commit()
    await db.refresh(result)
    return result


async def collect_python_screener_result(
    db: AsyncSession,
    result: ScreenerResult,
) -> bool:
    """Reconcile one queued Python scan and fire post-run hooks once complete."""
    result_data = result.result_data if isinstance(result.result_data, dict) else {}
    run_id = result_data.get("_python_research_run_id")
    if not isinstance(run_id, int) or result_data.get("_status") in {
        "completed",
        "failed",
        "canceled",
    }:
        return False

    # Result collection appends runner artifacts synchronously. Eager-load the
    # relationship here because an async SQLAlchemy session cannot perform a
    # lazy load from that synchronous file-protocol helper (it raises
    # MissingGreenlet and turns a handled scan refresh into HTTP 500).
    run = (
        await db.execute(
            select(ResearchRun)
            .options(selectinload(ResearchRun.artifacts))
            .where(ResearchRun.id == run_id)
        )
    ).scalar_one_or_none()
    if run is None:
        result.result_data = {**result_data, "_status": "failed"}
        result.error = "Isolated Python scan run is unavailable"
        await db.commit()
        return True

    if not collect_research_result(run):
        if run.status not in {"completed", "failed", "canceled"}:
            return False
    if run.status not in {"completed", "failed", "canceled"}:
        result.result_data = {**result_data, "_status": run.status}
        await db.commit()
        return True

    artifact = next(
        (
            item
            for item in run.artifacts
            if item.artifact_type == "batch" and item.name == "batch_cells"
        ),
        None,
    )
    cells = artifact.payload.get("value", {}).get("cells", []) if artifact else []
    matches = [
        cell.get("instrument_id")
        for cell in cells
        if isinstance(cell, dict)
        and cell.get("status") == "completed"
        and cell.get("value") is True
        and isinstance(cell.get("instrument_id"), int)
    ]
    result.matched_ids = matches
    result.result_data = {
        **result_data,
        "_status": run.status,
        "_coverage": {
            "universe_count": len(run.run_config.get("symbols", [])),
            "evaluated_count": len(cells),
            "excluded": run.dataset_manifest.get("exclusions", []),
        },
    }
    result.error = next(
        (
            item.get("message")
            for item in run.diagnostics
            if isinstance(item, dict) and item.get("message")
        ),
        None,
    )
    await db.commit()
    if run.status == "completed":
        screener = await db.get(ScreenerDefinition, result.screener_id)
        if screener is not None:
            await process_screener_post_run(db, screener, result)
    return True


async def run_screener(
    db: AsyncSession,
    screener: ScreenerDefinition,
) -> ScreenerResult:
    t_start = time.monotonic()
    run_at = datetime.now(UTC)

    instrument_ids = await _get_universe(db, screener)
    logger.info(f"Screener '{screener.name}' running on {len(instrument_ids)} instruments")

    matched_ids: list[int] = []
    result_data: dict[str, dict] = {}
    excluded: dict[str, dict[str, str]] = {}
    error: str | None = None

    try:
        # Bulk-load instruments with equity_detail and stats so filters don't N+1
        instr_result = await db.execute(
            select(Instrument)
            .options(
                selectinload(Instrument.equity_detail),
                selectinload(Instrument.stats),
            )
            .where(Instrument.id.in_(instrument_ids))
        )
        instruments = {i.id: i for i in instr_result.scalars().all()}

        # Coverage preflight: load every timeframe required by the condition
        # tree in one grouped snapshot before evaluating any instrument. This
        # keeps the evaluator DB/provider-free and prevents repeated D1/W1
        # dependency reads for broad universes.
        required_timeframes = _required_condition_timeframes(
            screener.conditions,
            screener.timeframe,
        )
        bars_by_instrument, raw_bars_by_instrument = await _load_bars_and_rows_by_instrument(
            db,
            instrument_ids,
            required_timeframes,
        )
        coverage_by_instrument, coverage_summary = await _preflight_screener_coverage(
            db,
            screener,
            instrument_ids,
            required_timeframes,
            raw_bars_by_instrument,
        )
        required_bars = _required_condition_bars(screener.conditions, screener.timeframe)

        for inst_id in instrument_ids:
            inst = instruments.get(inst_id)
            if inst is None:
                continue
            try:
                series_by_timeframe = bars_by_instrument.get(inst_id, {})
                data = series_by_timeframe.get(
                    screener.timeframe,
                    OHLCVSeries.from_orm_bars([]),
                )
                missing_timeframes = sorted(
                    (
                        timeframe
                        for timeframe in required_timeframes
                        if coverage_by_instrument.get(inst_id, {}).get(timeframe) is None
                        or coverage_by_instrument[inst_id][timeframe].status.value != "ready"
                    ),
                    key=lambda timeframe: timeframe.value,
                )
                if missing_timeframes:
                    first_missing = coverage_by_instrument.get(inst_id, {}).get(
                        missing_timeframes[0]
                    )
                    excluded[str(inst_id)] = {
                        "code": "coverage_missing_ohlcv",
                        "message": _screener_coverage_message(
                            first_missing,
                            required_bars.get(missing_timeframes[0], 2),
                            missing_timeframes,
                            screener.timeframe,
                        ),
                    }
                    continue
                matched, computed = await _evaluate_condition(
                    screener.conditions,
                    data,
                    inst,
                    screener.timeframe,
                    db,
                    series_by_timeframe=series_by_timeframe,
                )
                if matched:
                    matched_ids.append(inst_id)
                    result_data[str(inst_id)] = {k: v for k, v in computed.items() if v is not None}
            except Exception as e:
                logger.warning(f"Screener error on instrument {inst_id}: {e}")
                excluded[str(inst_id)] = {"code": "evaluation_error", "message": str(e)}

        result_data["_coverage"] = {
            "universe_count": len(instrument_ids),
            "evaluated_count": len(instrument_ids) - len(excluded),
            "excluded": excluded,
            "preflight": coverage_summary,
        }

        # Flush cache writes
        await db.commit()

    except Exception as e:
        error = str(e)
        logger.error(f"Screener '{screener.name}' failed: {e}", exc_info=True)

    duration_ms = int((time.monotonic() - t_start) * 1000)
    logger.info(
        f"Screener '{screener.name}' matched {len(matched_ids)}/{len(instrument_ids)} in {duration_ms}ms"
    )

    result = ScreenerResult(
        screener_id=screener.id,
        run_at=run_at,
        duration_ms=duration_ms,
        matched_ids=matched_ids,
        result_data=result_data,
        error=error,
    )
    db.add(result)
    await db.commit()
    await db.refresh(result)

    # Post-run: fire screener alerts and sync managed watchlists
    if not error:
        await process_screener_post_run(db, screener, result)

    return result


# ── Post-run: screener alerts + managed watchlist updates ────────────────────


async def process_screener_post_run(
    db: AsyncSession,
    screener: ScreenerDefinition,
    result: ScreenerResult,
) -> None:
    """
    Called after every successful screener run to:
      1. Diff matched_ids against the previous run and fire ScreenerAlerts.
      2. Sync managed watchlists linked to this screener.

    This is intentionally fire-and-forget and should not raise; errors are
    logged and swallowed so the main screener result is always persisted.
    """
    try:
        await _process_screener_alerts(db, screener, result)
    except Exception as e:
        logger.error("screener alert processing failed for screener %d: %s", screener.id, e)

    try:
        await _sync_managed_watchlists(db, screener, result)
    except Exception as e:
        logger.error("managed watchlist sync failed for screener %d: %s", screener.id, e)


async def _process_screener_alerts(
    db: AsyncSession,
    screener: ScreenerDefinition,
    result: ScreenerResult,
) -> None:
    """Diff current vs previous run and dispatch ScreenerAlert events."""
    # Load all active screener alerts for this screener
    alerts_result = await db.execute(
        select(ScreenerAlert).where(
            ScreenerAlert.screener_id == screener.id,
            ScreenerAlert.status == "active",
        )
    )
    alerts = list(alerts_result.scalars().all())
    if not alerts:
        return

    current_ids = set(result.matched_ids)

    for alert in alerts:
        # Determine previous matched set
        if alert.last_checked_run_id is None:
            prev_ids: set[int] = set()
        else:
            prev_result = await db.get(ScreenerResult, alert.last_checked_run_id)
            prev_ids = set(prev_result.matched_ids) if prev_result else set()

        entered = current_ids - prev_ids
        left = prev_ids - current_ids

        should_fire = (alert.trigger_type in ("entered", "both") and entered) or (
            alert.trigger_type in ("left", "both") and left
        )

        alert.last_checked_run_id = result.id

        if should_fire:
            alert.triggered_at = result.run_at
            if not alert.repeat:
                alert.status = "triggered"

            for event_kind, instrument_ids in (("entered", entered), ("left", left)):
                if event_kind == "entered" and alert.trigger_type not in ("entered", "both"):
                    continue
                if event_kind == "left" and alert.trigger_type not in ("left", "both"):
                    continue
                for instrument_id in sorted(instrument_ids):
                    db.add(
                        AlertFiringEvent(
                            user_id=alert.user_id,
                            instrument_id=instrument_id,
                            alert_type="screener",
                            alert_id=alert.id,
                            fired_at=result.run_at,
                            trigger_value=None,
                            condition_snapshot=json.dumps(
                                {
                                    "event": event_kind,
                                    "screener_id": screener.id,
                                    "screener_name": screener.name,
                                    "trigger_type": alert.trigger_type,
                                    "run_id": result.id,
                                }
                            ),
                        )
                    )

            # Dispatch in-app notification
            _dispatch_screener_alert_event(alert, screener, entered, left)

    await db.commit()


def _dispatch_screener_alert_event(
    alert: ScreenerAlert,
    screener: ScreenerDefinition,
    entered: set[int],
    left: set[int],
) -> None:
    """Publish a screener_alert_triggered event via the WebSocket manager."""
    try:
        import asyncio

        from app.websocket.manager import ws_manager

        payload = {
            "type": "screener_alert_triggered",
            "alert_id": alert.id,
            "screener_id": screener.id,
            "screener_name": screener.name,
            "trigger_type": alert.trigger_type,
            "entered_ids": list(entered),
            "left_ids": list(left),
            "triggered_at": wire_datetime(alert.triggered_at),
        }
        # Targeted delivery prevents one user's scan membership from leaking to another.
        loop = asyncio.get_event_loop()
        if loop.is_running():
            asyncio.ensure_future(ws_manager.broadcast_to_user(alert.user_id, payload))
    except Exception as e:
        logger.warning("Failed to dispatch screener alert event: %s", e)


async def _sync_managed_watchlists(
    db: AsyncSession,
    screener: ScreenerDefinition,
    result: ScreenerResult,
) -> None:
    """
    Update managed watchlists linked to this screener:
      - Add instruments that newly entered the screener results.
      - Mark instruments that left as departed (left_screener_at).
      - Remove items whose grace period has expired.
    """
    wl_result = await db.execute(
        select(Watchlist).where(
            Watchlist.screener_id == screener.id,
            Watchlist.is_managed.is_(True),
        )
    )
    watchlists = list(wl_result.scalars().all())
    if not watchlists:
        return

    current_ids = set(result.matched_ids)
    now = result.run_at
    grace_deadline = timedelta(days=GRACE_PERIOD_DAYS)

    for wl in watchlists:
        # Reload items fresh
        items_result = await db.execute(
            select(WatchlistItem).where(WatchlistItem.watchlist_id == wl.id)
        )
        items = list(items_result.scalars().all())
        item_map = {item.instrument_id: item for item in items}
        existing_ids = set(item_map)

        # Add newly matched instruments
        for inst_id in current_ids - existing_ids:
            new_item = WatchlistItem(
                watchlist_id=wl.id,
                instrument_id=inst_id,
                position=0,
                added_at=now,
            )
            db.add(new_item)

        # Handle departed and grace-period expiry
        for inst_id, item in item_map.items():
            if inst_id in current_ids:
                # Back in screener — clear any departed mark
                if item.left_screener_at is not None:
                    item.left_screener_at = None
            else:
                if item.left_screener_at is None:
                    # Just left — mark departure time
                    item.left_screener_at = now
                elif (now - item.left_screener_at) > grace_deadline:
                    # Grace period expired — remove
                    await db.delete(item)

        wl.last_screener_run_at = now

    await db.commit()


# ── Streaming entry point ─────────────────────────────────────────────────────


async def stream_screener(
    db: AsyncSession,
    screener: ScreenerDefinition,
) -> AsyncIterator[dict]:
    """
    Local-canonical screener that yields events as results arrive.

    Scans only the platform's canonical local history. Missing history is a
    per-instrument coverage error, never a provider request from a UI action.

    Yielded event shapes:
      {"type": "progress", "evaluated": int, "total": int, "matches": int}
      {"type": "match",    "instrument_id": int, "computed": dict}
      {"type": "error",    "instrument_id": int, "code": str, "message": str}
      {"type": "warning",  "code": str, "message": str}
      {"type": "done",     "evaluated": int, "total": int, "matches": int,
                           "duration_ms": int, "result_id": int, "coverage": dict}
    """
    t_start = time.monotonic()
    run_at = datetime.now(UTC)

    instrument_ids = await _get_universe(db, screener)
    total = len(instrument_ids)

    # Bulk-load instruments (with equity_detail and stats) to avoid N+1
    instr_result = await db.execute(
        select(Instrument)
        .options(
            selectinload(Instrument.equity_detail),
            selectinload(Instrument.stats),
        )
        .where(Instrument.id.in_(instrument_ids))
    )
    instruments: dict[int, Instrument] = {i.id: i for i in instr_result.scalars().all()}

    # Coverage preflight: all required timeframe snapshots are loaded before
    # the streaming evaluation phase. No provider or per-instrument data read
    # is performed while yielding matches.
    required_timeframes = _required_condition_timeframes(
        screener.conditions,
        screener.timeframe,
    )
    bars_by_instrument, raw_bars_by_instrument = await _load_bars_and_rows_by_instrument(
        db,
        instrument_ids,
        required_timeframes,
    )
    coverage_by_instrument, coverage_summary = await _preflight_screener_coverage(
        db,
        screener,
        instrument_ids,
        required_timeframes,
        raw_bars_by_instrument,
    )
    required_bars = _required_condition_bars(screener.conditions, screener.timeframe)

    evaluated = 0
    matched = 0
    matched_ids: list[int] = []
    result_data: dict[str, dict] = {}
    excluded: dict[str, dict[str, str]] = {}

    # ── Evaluation phase: consume only preflight snapshots ────────────────────
    for inst_id in instrument_ids:
        inst = instruments.get(inst_id)
        if inst is None:
            evaluated += 1
            continue
        try:
            series_by_timeframe = bars_by_instrument.get(inst_id, {})
            data = series_by_timeframe.get(
                screener.timeframe,
                OHLCVSeries.from_orm_bars([]),
            )
            missing_timeframes = sorted(
                (
                    timeframe
                    for timeframe in required_timeframes
                    if coverage_by_instrument.get(inst_id, {}).get(timeframe) is None
                    or coverage_by_instrument[inst_id][timeframe].status.value != "ready"
                ),
                key=lambda timeframe: timeframe.value,
            )
            if missing_timeframes:
                first_missing = coverage_by_instrument.get(inst_id, {}).get(missing_timeframes[0])
                excluded[str(inst_id)] = {
                    "code": "coverage_missing_ohlcv",
                    "message": _screener_coverage_message(
                        first_missing,
                        required_bars.get(missing_timeframes[0], 2),
                        missing_timeframes,
                        screener.timeframe,
                    ),
                }
                yield {"type": "error", "instrument_id": inst_id, **excluded[str(inst_id)]}
            else:
                ok, computed = await _evaluate_condition(
                    screener.conditions,
                    data,
                    inst,
                    screener.timeframe,
                    db,
                    series_by_timeframe=series_by_timeframe,
                )
                if ok:
                    matched += 1
                    matched_ids.append(inst_id)
                    result_data[str(inst_id)] = {k: v for k, v in computed.items() if v is not None}
                    yield {
                        "type": "match",
                        "instrument_id": inst_id,
                        "computed": result_data[str(inst_id)],
                    }
        except Exception as exc:
            logger.warning("Screener Pass 1 error on %d: %s", inst_id, exc)
            excluded[str(inst_id)] = {"code": "evaluation_error", "message": str(exc)}

        evaluated += 1
        if evaluated % 20 == 0:
            yield {"type": "progress", "evaluated": evaluated, "total": total, "matches": matched}

    # Flush indicator cache writes accumulated during local evaluation. Cache
    # persistence is optional, but failures must be visible and leave the
    # transaction usable for the durable result commit below.
    cache_warning = await _flush_indicator_cache(db)
    if cache_warning:
        yield {"type": "warning", **cache_warning}

    yield {"type": "progress", "evaluated": evaluated, "total": total, "matches": matched}

    coverage = {
        "universe_count": total,
        "evaluated_count": total - len(excluded),
        "excluded": excluded,
        "preflight": coverage_summary,
    }
    result_data["_coverage"] = coverage

    duration_ms = int((time.monotonic() - t_start) * 1000)
    logger.info(
        "Screener '%s' (stream) matched %d/%d in %dms",
        screener.name,
        matched,
        total,
        duration_ms,
    )

    result = ScreenerResult(
        screener_id=screener.id,
        run_at=run_at,
        duration_ms=duration_ms,
        matched_ids=matched_ids,
        result_data=result_data,
        error=None,
    )
    db.add(result)
    await db.commit()
    await db.refresh(result)

    # Post-run: fire screener alerts and sync managed watchlists
    await process_screener_post_run(db, screener, result)

    yield {
        "type": "done",
        "evaluated": evaluated,
        "total": total,
        "matches": matched,
        "duration_ms": duration_ms,
        "result_id": result.id,
        "coverage": coverage,
    }
