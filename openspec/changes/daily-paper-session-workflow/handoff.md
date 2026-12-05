# Handoff: daily paper-session workflow

## Delivered

- `aihf_ops.py paper-session` is a locked, one-shot command that plans, fetches
  missing raw prices, replans, and submits at most one carried-book
  continuation.
- The planner now exposes the parent's persisted LLM connection/model identity.
  The workflow submits the persisted `llm_connection_id` instead of resolving a
  possibly renamed connection by name.
- Session identity is `paper:<root_run>:<execution_date>:<digest>`; retries
  reuse it and monitor/replay an existing child.
- Overlap detection scans the selected chain and its lineage children by date
  range, so a child outside the 50-run history window still blocks a duplicate.
  Truncated lineage results fail closed instead of risking a duplicate.
- A legacy parent without a persisted LLM connection ID and model is rejected;
  name-only connection fallback and default substitution are both forbidden.
- The current connection's vendor/protocol/base URL must still match the
  parent's persisted identity; an edited or disabled connection fails closed.
- Transient `429`/`5xx`, request, cache, submission and monitoring failures are
  retried within `--max-attempts`; other `4xx` responses fail immediately,
  including when they arrive wrapped in a submission/monitoring error.

## Verification

- `research_app/backend/test_ops_paper_session.py`: workflow, lock, fetch,
  retry, overlap and connection-identity coverage.
- `hedge_fund/simulation/test_paper_session.py`: persisted parent identity.
- Full backend and frontend suites plus lint/build are run before commit.

## Remaining work

- Increment 4: daily account/positions/orders/decision-reason Web reporting.
- Increment 5: exchange-calendar catch-up for multiple missed sessions. The
  current command advances exactly one session and does not claim catch-up.
- Lineage children remain capped at 50; a truncated response blocks submission
  until an operator inspects the run. A date-addressable lookup would remove
  that operational interruption.
- Resuming an interrupted/failed child remains AIHF-019, not this workflow.
