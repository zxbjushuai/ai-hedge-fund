# Proposal: daily account report in the Web UI

## Why

AIHF-024 increment 4 requires the Web UI to show each simulated paper-trading
day: account value, cash, positions, fills, and the recorded reasons behind
buy/sell or no-trade outcomes. The result page previously showed a NAV chart, an
all-run trade log, and a decision-audit browser, but no single day-focused view
with historical navigation.

## What Changes

- Add a daily account report section to a completed or partial simulation
  result.
- Derive day rows from the existing NAV snapshots and trade log: account value,
  cash, invested equity, daily change, and trade count.
- Navigate valuation days with previous/next controls and a date selector.
- For the selected day, show positions valued with the cycle's valuation prices,
  that day's orders and fills, and signal reasoning for traded tickers.
- Fetch the existing cycle audit by `execution_date`; no new backend endpoint or
  database migration is required.
- Surface evidence-based no-trade explanations from the audit record: skipped
  tickers, risk clamps, all-abstained/failed signals, matched risk-adjusted
  targets, or a generic statement when the audit records no further rationale.
- Keep account value, cash, positions, and fills available for legacy runs that
  predate cycle auditing, with an explicit note that decision reasons are not
  recorded.

## Compatibility

The change is additive and read-only. Existing simulation submission,
carried-book continuation, cache, and audit semantics are unchanged. The frontend
service only gains an optional `execution_date` filter that the backend already
supports.

## Non-goals

- Adding a new backend read model or changing persisted simulation records.
- Merging multiple carried-book runs into one chain-wide timeline.
- Inferring a trade rationale when the audit contains no supporting evidence.
- Installing or enabling a scheduled paper-session workflow.

## Impact

- Backlog item: AIHF-024, increment 4 (daily Web reporting).
- Operators and reviewers can inspect a day's account state and recorded
  decisions without manually cross-referencing the full result payload.
