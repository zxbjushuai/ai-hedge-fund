# Handoff: bounded paper-session catch-up

## Delivered

- The planner accepts `max_sessions` (default 20, hard maximum 250) and selects
  every XNYS session after the parent valuation date whose regular close has
  passed, up to the target date and limit.
- One carried-book continuation now spans the selected range. The runner's
  existing cycle loop supplies daily T signal / T+1 open execution for every
  missed session without changing broker or price semantics.
- `catch_up` reports eligible and selected sessions, counts, the first pending
  unclosed session, and whether the safety limit was exceeded.
- `catch_up_limit_exceeded` fails closed before data fetch or submission.
- The workflow detects execution-session overlap with any descendant of the
  account chain, so a partial in-flight catch-up is monitored instead of
  duplicated, and a sibling ending on the parent valuation date is ignored.
- Only a direct child of the selected parent is treated as its continuation; an
  overlapping sibling of an ancestor fails closed as a divergent branch.
- After monitoring a partial child, the workflow replans from its new valuation
  date and submits the remaining sessions, bounded to five advance rounds.
- The session idempotency key includes the continuation start and final
  execution dates, so retries replay and different ranges cannot collide.
- `plan` and `paper-session` expose `--max-sessions`; the API validates 1..250.
- `docs/agent/paper-session-workflow.md` documents the cap and operator action.
- The planner scans session closes from one calendar for the whole range, so a
  near-limit catch-up stays fast instead of rebuilding a calendar per session.

## Verification

- Planner tests cover multi-session selection, exclusion of an unclosed target
  session, and the explicit limit state.
- Workflow tests cover one multi-session run, limit failure without side effects,
  parameter forwarding, and overlapping in-flight child detection.
- Full backend/frontend suites, lint, and build are run before commit.

## Remaining work

- AIHF-019: resume an interrupted/failed run in place from its last committed
  cycle. A completed parent remains the only carry source here.
- AIHF-024 increment 4: daily Web reporting for account value, cash, positions,
  fills, and decision reasons.
- Large backfills over 250 sessions remain unsupported.
