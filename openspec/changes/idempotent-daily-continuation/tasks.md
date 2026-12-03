# Tasks

- [x] 1. Add failing backend tests for an idempotent replay returning the same
  run and for distinct keys creating distinct runs.
- [x] 2. Add a failing migration assertion for the nullable key column and
  unique index.
- [x] 3. Add a failing ops test for the deterministic continuation key and run
  payload.
- [x] 4. Persist `idempotency_key`, add the additive migration, and implement
  route replay plus the race-safe lookup.
- [x] 5. Send the deterministic key from `aihf_ops.py continue` and document the
  replay behavior.
- [x] 6. Run focused tests, the full backend/frontend suite, lint, build, and
  self-review the diff.
- [x] 7. Update the backlog with this increment and the remaining AIHF-024
  split, then write the Chinese daily report.
