# Tasks

- [x] 1. Add additive persistence for run fee rate and initial persona refresh
  reason.
- [x] 2. Add resume-point validation and tests for status, contiguous cycles,
  exact book, opening NAV, and calendar alignment.
- [x] 3. Make completed/failed cycle audit persistence retry-safe without
  duplicate cycles, NAV points, ticker indexes, or trades.
- [x] 4. Restore durable persona state before continuing a run and cover retry
  state in tests.
- [x] 5. Reattach the same run from its last committed book without a duplicate
  opening NAV snapshot.
- [x] 6. Add the resume API, History action, and focused backend/frontend tests.
- [x] 7. Persist and validate a fund-spec fingerprint; reject legacy runs with
  unknown fee rates or no fingerprint.
- [x] 8. Run full verification, self-review, update backlog and handoff, and
  commit.
