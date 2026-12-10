# Handoff: raise the simulation ticker cap

## Delivered

- Added `SIMULATION_TICKER_LIMIT = 100` in
  `hedge_fund/simulation/limits.py` and reused it from the API schema,
  `SimRunner.create`, the ops ticker loader, and the matrix parser.
- Removed silent CLI truncation: over-limit selections now raise an explicit
  error naming the limit in both `aihf_ops.py` and the legacy manual
  `daily-pipeline.py` loader.
- The cached-universe selector shows `selected / 100`, disables additions at
  capacity, disables page selection when it would exceed the limit, and warns
  when a saved universe is already oversized. The workspace also blocks review
  for oversized selections; the server remains authoritative.
- Cache jobs keep their existing larger batched selection path. Direct cache
  fetch and simulation requests use the shared 100-ticker bound.

## Verification

- Focused backend boundary/engine/matrix tests: 24 passed.
- Focused 100-ticker no-LLM boundary run: 24 passed; the tested process took
  2.51 s wall time with 170,688 KB peak RSS.
- Full backend: `.venv/bin/python -m pytest research_app/backend hedge_fund -q`
  -> 538 passed, 39 deselected.
- Frontend: `npm --prefix research_app/frontend run test` -> 60 passed;
  `lint` and `build` passed.
- Static checks on changed Python: `isort --check-only`, `flake8 --select=F`,
  and `git diff --check` passed. Whole-file `black --check` remains
  pre-existing drift in long-lived modules and was not applied as unrelated
  churn.
- Review: `codex exec review --uncommitted` against
  `backup-20261210-090403` -> APPROVE, no actionable defects.

## Remaining work

- 100 remains a bounded increase. Raising it again requires a new runtime,
  memory, and LLM-cost review. The TypeScript display limit mirrors the Python
  constant and must be updated with it.
