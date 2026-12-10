# Proposal: raise the simulation ticker cap

## Why

AIHF-010 requires larger simulation universes. The cached-data and catalog paths
already accept saved universes with hundreds of securities, but simulation
requests stop at 50 and the ops CLI silently drops every ticker after the first
50. That default is low for research universes and silent truncation makes a run
look broader than it was.

## What Changes

- Define one 100-ticker simulation limit shared by the engine, API schema, and
  ops tooling.
- Reject over-limit requests explicitly instead of silently truncating them.
  The legacy manual `scripts/daily-pipeline.py` loader follows the same rule.
- Keep the existing preflight estimate and explicit cost confirmation as the
  cost-control boundary for larger universes.
- Show the limit and current selection count in the Web selector, and prevent
  adding selections past the limit.
- Add deterministic coverage for the new boundary and a 100-ticker engine run.

## Compatibility

Existing simulations and runs with 50 or fewer tickers are unchanged. Cache jobs
already support large selections through batching; the direct compatibility
fetch endpoint and matrix runner adopt the same bounded 100-ticker limit.

## Non-goals

- Changing portfolio construction, signal semantics, cache batching, or LLM
  concurrency.
- Removing the explicit preflight/cost-confirmation gate.
- Supporting unbounded universes or changing saved-universe storage limits.

## Impact

- Backlog: AIHF-010.
- API validation, ops CLI/matrix validation, simulation engine guard, and the
  cached-universe selector.
