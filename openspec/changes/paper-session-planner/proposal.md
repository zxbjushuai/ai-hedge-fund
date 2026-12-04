# Proposal: paper-session planner

## Why

AIHF-024 increment 1 made continuation retries duplicate-safe, but there is no
single read-only answer to the question a daily workflow must ask first: which
US market session should run next, from which completed account, and is its data
ready? Today `aihf_ops.py continue` falls back to the newest completed run and
lets preflight discover date and cache problems only after the operator or a
future scheduler has chosen an interval.

This increment adds that planning boundary without starting a simulation,
fetching data, enabling a timer, or changing trading semantics.

## What Changes

- Add a pure planner that selects the newest carryable completed run, resolves
  the next XNYS session after its valuation date, and reports signal, execution,
  and valuation dates.
- Classify the result as `ready`, `waiting_for_close`, `waiting_for_data`,
  `market_closed`, `already_current`, `no_parent`, or `parent_not_carryable`.
- Check raw price bars and fresh cache coverage for the benchmark and universe;
  report missing versus stale tickers without mutating the cache.
- Expose the plan at `GET /dashboard/sim/paper-session/plan` and through
  `aihf_ops.py plan`, with an optional requested parent and deterministic
  `as_of`/target date for tests.

## Compatibility

The feature is read-only and additive. Existing continuation, preflight, and
simulation endpoints are unchanged. The planner reuses the existing exchange
calendar, cache-coverage freshness rules, and carryable-run definition.

## Non-goals

- Starting a continuation, fetching data, or enabling a timer.
- Catching up multiple missed sessions or resuming a failed run (AIHF-019).
- Daily transaction/reason reporting in the Web UI.
- Changing any simulation execution or valuation behavior.

## Impact

- Backlog item: AIHF-024, second increment.
- Future scheduler callers get one stable planning contract instead of
  reimplementing calendar and readiness checks.
