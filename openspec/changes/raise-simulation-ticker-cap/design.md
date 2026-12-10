# Design: raise the simulation ticker cap

## Limit and enforcement

`SIMULATION_TICKER_LIMIT` is 100 and lives in the simulation package. The API
schema, `SimRunner.create`, the ops ticker loader, and the matrix parser use the
same constant. The engine validates the normalized universe as a final guard so
programmatic callers cannot bypass the API limit.

The API keeps Pydantic's request-size validation for fast rejection. Ops no
longer truncates a larger universe: it exits with a clear error naming the limit
so an accidental research universe is never silently narrowed. The legacy
manual `scripts/daily-pipeline.py` rolling-window loader follows the same
explicit-failure rule.

## Cost controls

The existing preflight returns the event-schedule upper bound and the run
endpoint requires `confirm_cost=true`. No new paid call path is introduced. The
100-ticker cap bounds the request size while the cache job path keeps its own
larger batched selection support.

## Web behavior

The simulation service exports the same display limit. The cached-universe
selector shows selected/limit, disables adding new rows at capacity, disables
page selection when it would exceed the limit, and warns when a saved universe
already exceeds it. The server remains authoritative.

## Tests

- Schema accepts 100 and rejects 101; the engine accepts 100 and rejects over.
- Ops loader and matrix parser preserve exactly 100 and fail above it.
- A deterministic 100-ticker, no-LLM simulation completes and persists its NAV.
- The selector shows the limit/capacity state in the frontend test suite.
