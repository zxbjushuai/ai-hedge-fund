# Proposal: Idempotent daily continuation

## Why

AIHF-024 requires a daily paper-trading workflow that can retry safely without
creating duplicate runs or trades. Carried-book continuation already exists,
but a retry after a lost HTTP response or a re-run of `aihf_ops.py continue`
can create another child from the same parent and interval. That makes the
account chain ambiguous and can duplicate simulated orders.

This is the first reviewable increment of AIHF-024. It adds an explicit
idempotency contract for simulation submission and uses it for daily
continuation. It does not enable a scheduler or claim that the remaining
paper-trading workflow is complete.

## What Changes

- Add an optional `idempotency_key` to `POST /dashboard/sim/run` and persist it
  with an additive unique index.
- Return the existing run when the same key is submitted again, before provider
  resolution or preflight work is repeated.
- Make `scripts/aihf_ops.py continue` derive a deterministic key from the parent
  run, continuation interval, universe, benchmark, connection, and model.
- Add API, runner, migration, and CLI regression tests.
- Record the remaining AIHF-024 work as separate one-run tasks.

## Compatibility

The field is optional and nullable, so existing clients and run rows are
unaffected. SQLite receives an additive column and unique index; no data reset
or destructive migration is needed. Replay returns the same `sim_id` and a
`deduplicated` status, which existing CLI callers can monitor normally.

## Non-goals

- Enabling a timer or scheduler.
- Exchange-calendar gating, missed-session detection, or data-readiness
  planning; these remain follow-up increments.
- Resume of partially completed runs (AIHF-019).
- Changing carried-book calculations, risk, or strategy behavior.

## Impact

- Backlog item: AIHF-024, first increment.
- Daily continuation retries become duplicate-free; arbitrary replay of
  simulation requests remains opt-in through the new field.
