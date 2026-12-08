# Design: resume an interrupted simulation

## Resume eligibility

`load_resume_point(db_path, sim_run_id)` reads only committed state. A run must
be `failed`, have at least one completed cycle numbered contiguously from 1, and
have an opening NAV snapshot plus a latest NAV row matching the last completed
cycle. The last cycle payload, cycle cash/NAV summary, NAV row, and run opening
capital must agree within one cent. Invalid metadata, books, or LLM concurrency
fail with `ResumeError`; ineligible status or missing cycles fail with
`SimulationNotResumable`.

Runs created before the run's fee rate and fund-spec fingerprint were persisted
have `NULL` in those columns and are rejected with an explicit `ResumeError`
instead of silently assuming the default fee. New runs persist the effective
`fee_rate` and a SHA-256 of the mandate with `capital` excluded, so a changed
strategy/risk/refresh policy/cadence cannot resume under an old book.

## Worker attachment

`SimRunner.resume(point, ...)` atomically claims the row only when it is still
`failed`, reattaches one process-local worker, and emits a `resumed` observation
carrying the persisted connection/provider/protocol/model identity. If worker
attachment fails after the claim, the runner registry entry is removed and the
row returns to `failed`.

Before claiming the row, the worker compares the current mandate's fingerprint
with the persisted one and fails closed on a mismatch or unreadable spec. The
`_run` path repeats the check after loading the spec, so a file edit between
attachment and execution cannot slip through.

## Cycle continuity

The worker uses the last completed cycle's serialized positions and cash as its
starting broker. It does not write another opening NAV snapshot. The cached
benchmark calendar must start on the original opening date and map the last
committed execution date to the corresponding cycle index; otherwise resume
fails closed. Benchmark NAV continues to use the original run capital so the
benchmark baseline does not change.

## Audit atomicity

`persist_completed_cycle` may upgrade an existing `failed` cycle row for the same
cycle number. It rejects an already-completed cycle, a duplicate NAV date, or a
duplicate trade date before committing. Ticker-index rows are reconciled in
place. `persist_failed_cycle` likewise reuses an existing failed row, so repeated
failure attempts do not accumulate duplicate audits.

## Persona state

`PersonaSignalEngine.restore_state` loads `sim_persona_state` for the run and
restores the effective signal, signal/source dates, snapshot and prompt keys,
valuation anchor, filing/earnings dates, pending fingerprint, failure count,
next retry cycle, last failure, and initial refresh reason. Legacy rows without
the new reason fall back to `bootstrap` only when a failed first evaluation left
no signal.

## API and Web

`POST /dashboard/sim/{sim_id}/resume` reloads the resume point, restores the
persisted LLM client with an exact provider/protocol/model check, attaches the
worker, and starts it. Missing runs return 404; non-resumable or inconsistent
runs return 409. Run summaries expose an optimistic `resumable` flag so History
can offer the action; the resume endpoint remains authoritative.
