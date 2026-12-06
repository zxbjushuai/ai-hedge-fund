# Proposal: bounded paper-session catch-up

## Why

The paper-session workflow currently advances exactly one XNYS session per
invocation. If an external scheduler misses a day, the account stays behind by
one session after every later invocation, so it can never become current unless
an operator runs the command repeatedly.

## What Changes

- Extend the read-only planner with a bounded catch-up window. It selects all
  closed XNYS sessions from the parent valuation date through the target date,
  up to an explicit maximum of 20 by default and 250 by request.
- Include the full selected range in the continuation so one simulation run
  processes every missed session with the existing carried-book and T/T+1
  semantics.
- Report catch-up metadata, including eligible and selected session dates and
  whether the safety limit requires an explicit override.
- Fail closed with `catch_up_limit_exceeded` rather than silently truncating a
  long gap or submitting an unexpectedly expensive run.
- Detect any overlapping in-flight child of the selected account chain, not only
  a child ending on the requested final date.
- Expose `--max-sessions` on `plan` and `paper-session` and document the bound.

## Compatibility

Single-session plans and continuations keep the same request and response
semantics. The default workflow now catches up to 20 closed sessions in one run
instead of one. The planner remains read-only and does not install or enable a
scheduler. Interrupted-run resume remains a separate backlog item (AIHF-019).

## Non-goals

- Installing a timer or changing repository scheduling policy.
- Resuming a failed/interrupted run in place.
- Daily account and decision-reason Web reporting (AIHF-024 increment 4).
- Bypassing price readiness, connection identity, or duplicate checks.

## Impact

- Backlog item: AIHF-024, fifth increment (bounded missed-session hardening).
- Operators can recover ordinary scheduler misses in one invocation while
  large backfills require an explicit, reviewed limit increase.
