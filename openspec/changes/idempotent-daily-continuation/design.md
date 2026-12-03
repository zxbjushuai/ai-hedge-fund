# Design: idempotent daily continuation

## Contract

`SimRunRequest.idempotency_key` is an optional, bounded, URL-safe token. It is
stored on `sim_run` and protected by a unique index. A missing key preserves
the current behavior exactly.

`POST /dashboard/sim/run` checks the key before resolving a provider or running
preflight. If a row already exists, it returns the existing `sim_id` with
`status: "deduplicated"`. The duplicate insert race is closed by the unique
index; the route resolves the winning row if `SimRunner.create` reports an
integrity error.

Replay is intentionally conservative: a key that points to a failed or
cancelled run returns that run rather than silently starting another one.
Operators who want a genuinely new attempt choose a new key, or wait for
AIHF-019 resume support. `cancelled` is a terminal state for CLI monitoring.

## CLI behavior

`aihf_ops.py continue` walks the carried-book lineage to the chain root and
hashes the continuation inputs into a stable key: root run id, selected parent
run id, requested end date, normalized universe, benchmark, connection name,
and model. Including the parent id keeps different books in a branched lineage
from collapsing into one run.

To retry safely, the command checks the selected parent's key first. When the
selected parent reaches the requested end, it also finds the chain run with
exactly that end date and rebuilds the key from that run's stored connection
and model plus its own parent id. Those are the settings the original
continuation actually used, even if a later run changed the model or
connection. A returned run is replayed only if it is the selected parent, one
of its ancestors, or a direct child of the selected parent, so a sibling branch
cannot satisfy the lookup. Existing continuations are resolved before the
new-submission date guard, so an older retry still works after the chain has
advanced. A genuinely new continuation must still end after the selected
parent valuation date.

## Storage and migration

`sim_run.idempotency_key` is nullable. The model declares a unique index, and
the existing additive SQLite migration creates the column and index for older
databases. Multiple `NULL` values remain allowed, so standalone simulations and
historical rows need no backfill.

## AIHF-024 split

1. **This change:** idempotent continuation and duplicate-safe retries.
2. Paper-session planner: exchange calendar, signal/execution/valuation dates,
   latest completed parent, missing/stale data, and market-closed states.
3. Opt-in scheduled workflow: one session per date, retry policy, locking, and
   no timer enabled without explicit operator authorization.
4. Daily Web reporting: account value, cash, positions, fills, and recorded
   buy/sell/no-trade reasons with date navigation.
5. Hardening and operations: missed sessions, interrupted-run dependency
   (AIHF-019), and end-to-end acceptance evidence.

## Alternatives considered

- Query children by parent and date instead of storing a key: cheaper, but it
  cannot close the concurrent-submit race and makes intentional new attempts
  indistinguishable from retries.
- Deduplicate every carried run automatically: too restrictive for manual
  experiments and backtests that intentionally rerun a parent.
- Only deduplicate in the CLI: leaves Web and future scheduler callers able to
  duplicate the same logical submission.
