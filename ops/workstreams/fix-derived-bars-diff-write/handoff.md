# fix/derived-bars-diff-write

Created from `staging` at `18ce11310fc6b2d5ea8b84de5c719cf1a474a0db`.

## Human authorization

- Recorded at: 2026-12-06T01:31:16.670655+00:00
- Request: Write derived W1/MN bars as a diff against stored rows instead of delete-all and reinsert, to cut ohlcv_bar churn, vacuum and WAL load
- Closure authorization: pending; do not integrate or deploy until the human explicitly authorizes closure.
- Planning state: draft; the implementation agent must complete scope, acceptance criteria, tests, and local validation profile before creating a goal.

Update this handoff at each coherent boundary.
