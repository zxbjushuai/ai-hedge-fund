# Proposal: daily paper-session workflow

## Why

AIHF-024 now has duplicate-safe continuation and a read-only planner, but an
operator or external scheduler still has to translate the plan into cache jobs
and a continuation by hand. That translation is where duplicate submissions,
overlapping invocations, and inconsistent retry behavior can creep in.

This increment adds one bounded, opt-in execution command. It does not install
or enable any timer.

## What Changes

- Add `aihf_ops.py paper-session`, a one-shot workflow that asks the planner for
  the next session, fetches the minimum missing raw-price range, replans, and
  submits at most one carried-book continuation for that account and session.
- Hold a non-blocking process lock around the workflow so two scheduler
  invocations cannot plan and submit at the same time.
- Use a stable session idempotency key and replay an existing child instead of
  creating another run for the same account/session.
- Retry transient submission or monitoring failures only with the same
  idempotency key. Terminal failed/cancelled simulations are reported, not
  silently re-run.
- Report terminal wait states (`already_current`, `market_closed`,
  `waiting_for_close`) as success without fetching or submitting.
- Document the manual command and explicit opt-in scheduling requirements.

## Compatibility

The planner, continuation API, and simulation semantics are unchanged. The new
workflow is additive and inherits the parent run's universe, benchmark, capital,
connection, and model. Existing `plan` and `continue` commands remain available.

## Non-goals

- Installing, enabling, or modifying a systemd timer.
- Catching up multiple missed sessions (AIHF-024 increment 5).
- Resuming an interrupted run (AIHF-019).
- Daily transaction/reason reporting in the Web UI (AIHF-024 increment 4).

## Impact

- Backlog item: AIHF-024, third increment.
- Operators gain one safe entry point for an external scheduler while the
  repository keeps its no-scheduled-pipeline default.
