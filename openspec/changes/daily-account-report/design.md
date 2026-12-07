# Design: daily account report in the Web UI

## Data sources

- `SimResult.nav_curve` supplies one row per valuation day with NAV, cash,
  invested equity, benchmark NAV, and ending share counts. NAV snapshots are
  written with the cycle execution date, and the same day's close is used for
  valuation.
- `SimResult.trades` supplies authoritative fills with cycle date, side,
  quantity, price, fee, and total.
- `GET /dashboard/sim/{sim_id}/cycles?execution_date=YYYY-MM-DD` resolves the
  cycle audit for the selected day. The full detail endpoint then supplies
  signal reasoning, orders, skips, risk clamps, and valuation prices.

No backend contract or persistence change is required.

## Read model

`src/lib/daily-account.ts` contains pure helpers:

- `buildDailyAccountDays` sorts NAV points by date, computes daily change from
  the prior NAV, and counts that day's trades.
- `buildDailyPositions` joins ending share counts with cycle valuation prices
  (falling back to signal marks and execution prices). It reports value and
  weight against ending equity; without an audit it shows shares only.
- `buildDecisionReasons` selects signal records for traded tickers, or all
  produced signals with meaningful conviction when the day had no trades. The
  UI renders only `produced` signals as trade reasons and summarizes abstained
  or failed persona signals separately.
- `describeNoTradeEvidence` only states what the audit proves:
  - skipped tickers and reasons;
  - risk clamp transitions;
  - every signal abstained or failed;
  - no orders because current share counts equal the order builder's
    floor-of-target shares for every executable ticker: `equity_before` is
    sized with signal-day/sizing marks, target shares divide by the
    execution-day price, and tickers without an execution price are skipped
    just as `build_orders` skips them. An empty execution-price map never falls
    back to signal marks for this claim;
  - orders generated without fills;
  - otherwise, an explicit "audit does not record an additional trade
    rationale" message.

## UI behavior

- The report defaults to the latest valuation day.
- Previous/next buttons and a date selector provide historical navigation.
- Header metrics show account value, cash, invested equity, and daily change.
- The selected day shows positions at close, orders/fills, and recorded decision
  reasons.
- A loading state covers the audit fetch; failures show an inline error with a
  retry button while preserving daily NAV/cash/position data already available
  from the result payload.
- Runs without cycle audit show account and trade data with an explicit
  limitation message. When no audit is available, loading, or the fetch failed,
  the order section never claims that no orders were recorded; it distinguishes
  unavailable order data from an audit that records a no-order day.

## Correctness notes

- Signal, execution, and valuation dates remain distinct: the UI labels the
  cycle's signal date, execution date, and states that valuation uses the
  execution-day close.
- No lookahead is introduced; the report only reads persisted audit records.
- A stale audit response from a previously selected day is ignored until its
  execution date matches the selected valuation day.
