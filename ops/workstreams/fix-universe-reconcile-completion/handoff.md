# fix/universe-reconcile-completion

Created from `staging` at `368c95bdd0d983017b2804965803e2ddf9d898cb`.

## Human authorization

- Recorded at: 2026-11-30T12:18:08.805535+00:00
- Request: Yes, fix all three (daily universe reconciliation never completes; weekly seed fails on Alpaca total-only pages)
- Closure authorization: pending; do not integrate or deploy until the human explicitly authorizes closure.
- Planning state: draft; the implementation agent must complete scope, acceptance criteria, tests, and local validation profile before creating a goal.

Update this handoff at each coherent boundary.

## Implementation (subagent)

- Daily cron `reconcile_market_universe` now plans units (`plan_reconciliation_units`) and enqueues only the first unit; each `reconcile_market_universe_unit(units, index, day)` job enqueues the next in a shielded `finally` (chain, one unit in flight) with `_job_id=market-universe-reconcile:<UTC day>:<index>:<unit>`; CTA+Nasdaq stay one unit (NMS union needs same cycle). Core D1 coverage runs as its own job. Without Redis it runs units inline, each failure-isolated.
- `_reconcile_rows_in_batches`: commits every `MARKET_UNIVERSE_RECONCILE_BATCH_SIZE` (500) rows, replays a deadlocked batch up to `MARKET_UNIVERSE_DEADLOCK_RETRIES` (4). Cause: the whole provider ran in one transaction holding instrument row locks for minutes vs. mastering/dedup/ETF-holdings writers that lock in other orders. Name updates skipped when unchanged.
- `reap_stale_reconciliation_runs` (updated_at older than `MARKET_UNIVERSE_RUN_STALE_AFTER_SECONDS`=14400) at start of each unit; cancel closes row as `cancelled` via fresh session; run row committed before first provider call.
- `seed_universe` pages total-only responses by offset.

Test evidence: see commit message / orchestrator report.
