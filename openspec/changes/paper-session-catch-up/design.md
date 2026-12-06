# Design: bounded paper-session catch-up

## Planner contract

`plan_paper_session(..., max_sessions=20)` computes XNYS sessions in
`(parent valuation date, target date]`. A session becomes eligible only after
its regular close has passed relative to `as_of`; a still-open target session is
never evaluated with an incomplete bar.

- If the account is already current, return `already_current`.
- If there are no eligible sessions, keep `market_closed` or
  `waiting_for_close` behavior for the next session.
- If the eligible count exceeds `max_sessions`, return
  `catch_up_limit_exceeded` with `next_action=raise_catch_up_limit`; do not fetch
  data or expose an actionable continuation.
- Otherwise the session's `execution_date` and valuation date are the last
  eligible session, and `continuation` spans from the parent valuation date to
  that session. One run therefore processes all missed sessions with the normal
  daily cycle loop, carried broker, and T signal / T+1 open execution.

The plan adds a `catch_up` object with the configured maximum, eligible session
dates/count, selected session dates/count, and the first pending session, if
any. The existing top-level parent, session, data, continuation, and next-action
fields remain compatible.

## Data readiness

Data checks cover every selected session plus the parent valuation date. Missing
or stale bars still produce `waiting_for_data` and the same minimal cache-job
fetch/replan workflow. The catch-up limit is checked before data planning so an
unexpectedly long gap cannot trigger a large fetch or simulation.

## Duplicate protection

The workflow compares the executed sessions of the desired continuation range
with all direct children of the selected account chain and with lineage
children. Any overlapping child that is pending, running, cancelling, completed,
or terminal is handled by the existing replay/monitor/terminal-failure path. A
date-range overlap is enough: requiring an exact end-date match would miss a
partial catch-up left in flight by a previous invocation. The comparison is
exclusive at the start boundary because the start date is the signal/valuation
day and executes no cycle, so a sibling ending on the parent valuation date is
not a duplicate. Only a direct child of the selected parent is accepted as its
continuation; an overlapping child of an ancestor is a divergent branch and
fails closed with an explicit conflict error for operator review, even when a
direct child is also present.

When a monitored child ends before the requested target, the workflow replans
from the child's new valuation date and submits the remaining sessions. It
allows at most five advance rounds per invocation and exits `1` with an explicit
rerun instruction rather than reporting success early.

Lineage truncation continues to fail closed. The idempotency key remains rooted
at the account root and includes the full continuation range (start and final
execution dates) plus immutable inputs, so retries replay the same run without
colliding with a different range that ends on the same session.

## Limits and states

- Default maximum: 20 sessions per invocation.
- Hard API/CLI maximum: 250 sessions.
- `catch_up_limit_exceeded` is failure (`exit 1`) and instructs the operator to
  rerun with an explicit larger `--max-sessions` after reviewing cost.
- No timer is added or enabled.
