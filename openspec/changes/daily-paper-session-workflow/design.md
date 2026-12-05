# Design: daily paper-session workflow

## Contract

`aihf_ops.py paper-session` is a one-shot orchestration command. It calls the
read-only planner, resolves any missing price data for the immediate next
session, and submits a carried-book continuation only when the plan is `ready`.
It never installs a timer and never loops over several missed sessions.

Exit codes distinguish operational outcomes:

- `0`: no action needed, already current, or a continuation completed.
- `1`: workflow failure or a terminal failed/cancelled child.
- `75`: another paper-session process currently holds the lock.

## Locking and uniqueness

The workflow uses an advisory `flock` on `logs/ops/paper-session.lock`. The
operating system releases the lock when the process exits, so a killed process
does not leave a permanent logical lock. The lock covers planning, cache fetch,
replanning, and submission.

The idempotency key includes the account root run, execution session date, and
immutable execution inputs. A retry therefore resolves to the same submitted
run even if the chain advanced. The first ready plan is pinned for all
submission retries, so a retry cannot silently advance to a newer session. The
workflow also checks the selected parent's lineage by date range: a run that
already covers the execution date is treated as complete, and an overlapping
pending/running/cancelling run is monitored rather than submitted again.
If a lineage response is truncated, the workflow fails closed instead of
guessing that no duplicate exists.

## Data fetch

For `waiting_for_data`, the workflow posts one cache job for the parent
universe and benchmark using the planner's required start/end dates. The job
uses `force=true` when the planner reports `force_refresh`. After the job
finishes, the workflow replans instead of assuming that a partial cache job made
the session ready.

## Retry policy

`--max-attempts` (default 2) bounds retries of transient exceptions from the
cache job, preflight, submission, or monitoring. Every simulation retry reuses
the same idempotency key. A completed child is replayed, an in-flight child is
monitored, and a failed/cancelled child is returned as a terminal failure;
automatically starting a new run would be a separate trading decision.
Wrapped submission/monitoring errors retain the underlying HTTP status, so a
rejected `4xx` submission is never retried as if the outcome were unknown.

The lock is acquired before retries so a second scheduler invocation cannot
submit concurrently. The command remains safe to invoke repeatedly: after a
successful child, the planner returns `already_current` for the same target.

## Parent identity

The planner response is extended with the parent's persisted LLM connection and
model identity. The workflow inherits these fields exactly, avoiding a silent
fallback to the configured default connection when the account was last valued
with a different model. A legacy parent without a persisted connection ID and
model identity is rejected with an actionable error; the operator must use
`continue` with explicit choices instead. A name-only legacy connection is not
enough because resolving it could silently fall back to the default provider.
Before submission the workflow also compares the current connection record with
the parent's persisted vendor, protocol, and base URL. An edited or disabled
connection fails closed instead of continuing the account against a different
endpoint.

## Scheduling boundary

Documentation may show an external timer example, but the repository ships no
timer and this change does not install one. Enabling a schedule remains an
explicit operator action.
