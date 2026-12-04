# Design: paper-session planner

## Contract

`plan_paper_session(db_path, as_of=None, target_date=None, parent_run_id=None)`
is read-only. It returns the requested timestamp, New York target date, parent
run summary, session dates, data-readiness detail, the next operator action, and
the continuation interval when one is actionable.

The planner uses the exchange-calendar session immediately after the parent's
last NAV date. For a parent valued at T, the child interval is `T..E`; the
simulation therefore uses T as its signal date and E as both execution and
valuation date. This matches the runner's existing T signal / T+1 open behavior
and avoids inventing a second date convention.

## Parent selection

Without `parent_run_id`, the newest `completed` run that has a final NAV and a
valid closing book is selected. Carryability is delegated to the same
`load_carried_book` validation used by continuation, so a run whose latest
completed cycle lacks a payload, or whose cash/NAV disagrees with its final
snapshot, cannot hide an older valid account. An explicitly requested run must
itself be carryable; invalid or unknown explicit parents return
`parent_not_carryable` rather than silently choosing another account.

## Calendar and status precedence

`target_date` defaults to the New York calendar date of `as_of`. The planner
checks conditions in this order:

1. no carryable parent -> `no_parent` or `parent_not_carryable`
2. parent valuation is on or after the target -> `already_current`
3. next session is after the target -> `market_closed`
4. the next execution session has not closed -> `waiting_for_close`
5. required raw bars are missing -> `waiting_for_data`
6. coverage is not fresh -> `waiting_for_data`
7. otherwise -> `ready`

`waiting_for_close` deliberately skips data checks because a session bar fetched
before its close is provisional. This guard depends only on the execution
session clock, not on the requested target date, so a later target cannot make
the planner recommend provisional data. The planner does not decide whether to
loop across several missed sessions; it always exposes the immediate next
session.

## Data readiness

Readiness is evaluated over the parent valuation date and the next execution
session. The benchmark and every universe ticker need raw cached bars for all
required sessions. A missing bar is `missing`; complete bars without a fresh
complete price-coverage interval are `stale`. Freshness reuses
`plan_price_fetch`, the same 24-hour, final-close-aware rule used by the cache
service.

The response includes per-ticker missing dates and the suggested fetch start so
the next increment can fetch the minimum gap. If invalid or missing bars sit
inside a fresh complete coverage interval, a normal incremental fetch would skip
them; the plan sets `fetch_force` and `force_refresh` so the operator or future
scheduler uses the cache service's forced refresh path. It never writes cache
rows.

## API and CLI

`GET /dashboard/sim/paper-session/plan` accepts optional `as_of`, `target_date`,
and `parent_run_id`. `aihf_ops.py plan` prints a compact human summary by
default and the full JSON with `--json`; it does not create an idempotency key
or submit a run.

## Alternatives considered

- Fold planning into `continue`: convenient, but it would keep calendar and
  readiness errors after the command has already committed to a submission.
- Build the scheduler first: would duplicate planning logic and make retries
  harder to test independently.
- Infer market sessions from cached benchmark bars: cheaper, but cannot expose
  a closed market before data exists and is not an exchange calendar.
