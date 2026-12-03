# Handoff: idempotent daily continuation

## Status

Implemented and verified as the first increment of AIHF-024; the scheduler,
calendar/readiness planner, and daily decision-reporting UI remain open.

## Contract

- `SimRunRequest.idempotency_key` is optional and bounded.
- `POST /dashboard/sim/run` returns the existing run with
  `status: "deduplicated"` when the key was already used.
- `aihf_ops.py continue` derives a stable key from the continuation inputs.
- A failed replay is returned as-is; AIHF-019 remains the resume path.
- Replaying a run whose status is `cancelled` returns immediately.

## Verification

- Backend: `462 passed, 39 deselected` for `research_app/backend hedge_fund`.
- Frontend: `43 passed`; lint clean; production build succeeded.
- Migration test asserts the nullable column and unique index.
- Review found and fixed: chain-root retry identity, replay before provider
  work, parent-branch key separation, retry before the end-date guard, rejection
  of new same-day continuations, and terminal handling for cancelled replays.
