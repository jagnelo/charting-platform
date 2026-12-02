# fix/bar-observation-dedup-retention

Created from `staging` at `368c95bdd0d983017b2804965803e2ddf9d898cb`.

## Human authorization

- Recorded at: 2026-12-02T16:17:22.508122+00:00
- Request: clean unnecessary resources from storage, be sure to do this regularly whenever these items no longer make sense to keep, especially given we are low on storage
- Closure authorization: pending; do not integrate or deploy until the human explicitly authorizes closure.
- Planning state: draft; the implementation agent must complete scope, acceptance criteria, tests, and local validation profile before creating a goal.

Update this handoff at each coherent boundary.

## Implementation status (2026-12-02)

- Writer `_record_bar_observations` (market_data.py) pre-fetches the latest stored observation per bar key (window ROW_NUMBER, portable PG/SQLite) and drops identical rows; revisions are inserted. `on_conflict_do_nothing` retained.
- Prune: `services/market_bar_observation_retention.py`, task `prune_bar_observations_task`, cron :26/:56, settings `MARKET_BAR_OBSERVATION_RETENTION_*`. Resumable via a redis cursor (`retention:market_bar_observation:after_id`).
- Reader audit: only `ohlcv_coverage.reconcile_ohlcv_storage` (now deterministic latest-wins) consumes observations; `instrument_dedup` only re-keys them; `bar_agreement` reads `ohlcv_bar`.
- No migration. Not marked ready_for_integration; disk reclaim happens only after deploy (plain DELETE frees space for reuse, not to the OS; VACUUM FULL/pg_repack is a separate operator step).
