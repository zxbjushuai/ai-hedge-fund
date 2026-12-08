# Proposal: resume an interrupted simulation from its last committed cycle

## Why

A simulation that fails after committing one or more cycles cannot currently be
continued. AIHF-019 requires restart-safe recovery from the exact persisted
book, rather than starting a child from a completed parent or rerunning the
whole range.

## What Changes

- Add a read model that validates a failed run and derives its resume point from
  the last completed cycle, NAV snapshot, and deterministic audit book.
- Reattach a worker to the same run and start at the next cycle without writing a
  second opening NAV snapshot.
- Upgrade the audit row of a previously failed cycle in place when the retry
  succeeds, while rejecting duplicate completed cycles, NAV dates, or trades.
- Restore durable persona state so a resumed run keeps its original bootstrap or
  universe-entry reason, signal, valuation anchor, filing/earnings dates, and
  retry/backoff state.
- Fail closed when cached calendar alignment or persisted book consistency has
  changed since the run began.
- Expose `POST /dashboard/sim/{sim_id}/resume` and a History action for failed
  runs with a committed cycle.

## Compatibility

Completed, cancelled, and pre-cycle failed runs are not resumable. Resume reuses
the same `sim_run` row and identity, so existing status/result/audit endpoints
continue to work. Carried-book continuation of a completed parent is unchanged.

## Non-goals

- Automatically resuming runs at backend startup.
- Changing the scheduled-workflow policy or enabling a timer.
- Rerunning a completed run or creating a child run for recovery.

## Impact

- Backlog: AIHF-019 and AIHF-024 increment 5b.
- Additive database columns for the original fee rate, fund-spec fingerprint,
  and initial persona refresh reason; no table reset or data deletion. Runs
  without a persisted fee rate or fingerprint fail closed rather than assuming
  defaults or a possibly changed mandate.
