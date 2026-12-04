# Handoff: paper-session planner

## Status

Implemented and verified as AIHF-024 increment 2 on 2026-12-04. The scheduler,
missed-session catch-up, Web reporting, and interrupted-run resume remain open.

## Contract

- Planning is read-only and never submits a run or fetches prices.
- The next XNYS session after the parent valuation date is the execution and
  valuation date; the parent valuation date remains the signal date.
- Parent carryability reuses `load_carried_book`, so planner selection matches
  continuation validation instead of trusting an earlier completed payload.
- The execution-close guard depends only on the session clock, not the target
  date, so a later target cannot expose provisional bars.
- `waiting_for_data` distinguishes missing bars from stale coverage.
- `fetch_force` / `force_refresh` mark bars that a normal incremental fetch would
  skip because a fresh complete coverage interval already covers them.
- Missed-session catch-up and scheduler behavior remain later increments.

## Verification

- Focused planner/API/CLI tests: 19 passed.
- Full backend suite: 481 passed, 39 deselected.
- Frontend: 43 tests passed; lint clean; production build succeeded.
- `codex exec review --base backup-20261204-090432` found no actionable
  correctness issues after fixes.
- Live read-only plan: parent run 16 valued 2026-08-18, next XNYS session
  2026-08-19 (execution/valuation), data `stale` for SPY/AAPL/MSFT, next action
  `fetch_prices`, no forced refresh required.
