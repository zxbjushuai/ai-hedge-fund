# Handoff: resume an interrupted simulation

## Delivered

- Failed runs with at least one committed cycle can be resumed in place from the
  exact persisted book without creating a child run.
- Resume reuses the same `sim_run` row, skips a duplicate opening NAV, and starts
  at the cycle after the last committed cycle.
- Cycle audit retries upgrade a prior failed row and reject duplicate completed
  cycles, NAV points, or trades.
- Persona signal, source dates, valuation anchor, filing/earnings dates, retry
  backoff, and initial refresh reason are restored before continuing.
- The API validates the persisted LLM identity and exposes
  `POST /dashboard/sim/{sim_id}/resume`; History offers `Resume Sim #N` for
  failed runs with committed cycles.
- Calendar shifts, missing last execution dates, inconsistent books, and
  non-resumable statuses fail closed.
- Resume revalidates the persisted fund-spec fingerprint against the current
  mandate and rejects runs that predate fee-rate/fingerprint persistence.

## Verification

- `hedge_fund/simulation/test_resume.py` covers partial completion, exact book
  continuity, no duplicate NAV/trades, failed-cycle upgrade, status rejection,
  tampered-book rejection, and calendar-shift rejection.
- `test_persona_state.py` covers restored signal/reason/retry state.
- `research_app/backend/test_resume_api.py` covers route success and 404/409
  mapping; the Simulation workspace test covers the History action.
- Full backend/frontend suites, lint, and build are run before commit.
- `test_resume.py` also covers a changed mandate and `NULL` legacy fee/spec
  columns.

## Remaining work

- Resume does not happen automatically at startup; an operator must choose it.
- The `resumable` summary flag requires persisted fee/fingerprint columns but
  remains optimistic about the book; the endpoint revalidates and can return
  409 for a stale or inconsistent book.
- AIHF-024 still needs end-to-end scheduled paper-session acceptance evidence.
