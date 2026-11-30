# fix/etf-holdings-missing-greenlet

Created from `staging` at `368c95bdd0d983017b2804965803e2ddf9d898cb`.

## Human authorization

- Recorded at: 2026-11-30T12:18:20.908004+00:00
- Request: Yes, fix all three (ETF holdings refresh and classification crons fail with MissingGreenlet)
- Closure authorization: pending; do not integrate or deploy until the human explicitly authorizes closure.
- Planning state: draft; the implementation agent must complete scope, acceptance criteria, tests, and local validation profile before creating a goal.

Update this handoff at each coherent boundary.

## Root cause and fix (2026-11-30)

- Cron 2 (classification): `reconcile_snapshot_constituents` ends with `await db.refresh(snapshot)`, which expires `snapshot.rows`. `reconcile_all_etf_holdings_classifications` then computed `after`/`remaining` from `snapshot.rows` (lazy load -> MissingGreenlet, former lines 1477-1480). Fixed by reloading the snapshot (selectinload rows -> constituent_instrument -> equity_detail, populate_existing) via `_load_latest_classification_snapshot`.
- Cron 1 (refresh): profiles were bulk-loaded once and reused across the loop. A failing/rolled-back ETF expires objects loaded up front, so the next profile's `.instrument`/`.adapter_key` read lazy-loaded (`_apply_known_route_metadata`, `_record_failure`). Fixed by iterating ids and `_reload_profile` (flush, populate_existing, selectinload instrument) before each read; same fix in the capability canary loop.
- Not caused by commits (the loops do not commit; session factory keeps expire_on_commit=False, unchanged). The 2d14d678 instrument merge is not required for the failure; reload also tolerates profiles deleted mid-run.
- Tests: `backend/tests/integration/test_etf_holdings_refresh_greenlet_postgres.py` (failed pre-fix with MissingGreenlet at etf_holdings_refresh.py:1480 and in `_record_failure`; pass post-fix).
