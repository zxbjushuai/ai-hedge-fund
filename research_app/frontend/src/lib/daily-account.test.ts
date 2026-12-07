import { describe, expect, it } from 'vitest';
import type { CycleRecordAudit, SimNavPoint, SimTrade } from '@/services/simulation-api';
import {
  buildDailyAccountDays,
  buildDailyPositions,
  buildDecisionReasons,
  describeNoTradeEvidence,
} from './daily-account';

const navCurve: SimNavPoint[] = [
  { date: '2026-08-14', nav: 100000, cash: 60000, equity: 40000, benchmark_nav: 100000, positions: { AAPL: 100 } },
  { date: '2026-08-17', nav: 101000, cash: 50000, equity: 51000, benchmark_nav: 100500, positions: { AAPL: 100, MSFT: 20 } },
];

const trades: SimTrade[] = [
  { id: 1, date: '2026-08-17', ticker: 'MSFT', side: 'BUY', quantity: 20, price: 500, fee: 1, total_amount: 10001 },
  { id: 2, date: '2026-08-17', ticker: 'AAPL', side: 'SELL', quantity: 10, price: 200, fee: 1, total_amount: 2000 },
];

function record(overrides: Partial<CycleRecordAudit> = {}): CycleRecordAudit {
  return {
    fund: 'test',
    as_of: '2026-08-14',
    execution_date: '2026-08-17',
    universe: ['AAPL', 'MSFT'],
    marks: { AAPL: 200, MSFT: 500 },
    execution_prices: { AAPL: 201, MSFT: 501 },
    valuation_prices: { AAPL: 202, MSFT: 502 },
    skipped: [],
    strategies: [{
      name: 'core',
      slice: 1,
      signals: [
        { model_name: 'buffett', ticker: 'AAPL', date: '2026-08-14', value: 0.8, status: 'produced', failure: null, reasoning: 'Durable moat.', metadata: {} },
        { model_name: 'graham', ticker: 'MSFT', date: '2026-08-14', value: -0.4, status: 'produced', failure: null, reasoning: 'Valuation stretched.', metadata: {} },
      ],
      convictions: { AAPL: 0.8, MSFT: -0.4 },
      weights: { AAPL: 0.6, MSFT: 0 },
    }],
    target_weights: { AAPL: 0.6 },
    clamps: [],
    final_weights: { AAPL: 0.6 },
    equity_before: 100000,
    cash_before: 60000,
    orders: [],
    fills: [],
    positions: { AAPL: 100, MSFT: 20 },
    cash: 50000,
    nav: 101000,
    ...overrides,
  };
}

describe('daily account report helpers', () => {
  it('builds sorted day rows with daily change and trade counts', () => {
    const days = buildDailyAccountDays([...navCurve].reverse(), trades);
    expect(days.map(day => day.date)).toEqual(['2026-08-14', '2026-08-17']);
    expect(days[0].dayChangePct).toBeNull();
    expect(days[1].dayChangePct).toBeCloseTo(1);
    expect(days[1].tradeCount).toBe(2);
    expect(days[1].positionCount).toBe(2);
  });

  it('values reported positions with the cycle valuation prices', () => {
    const positions = buildDailyPositions(record());
    expect(positions).toEqual([
      { ticker: 'AAPL', shares: 100, price: 202, value: 20200, weightPct: 20200 / 51000 * 100 },
      { ticker: 'MSFT', shares: 20, price: 502, value: 10040, weightPct: 10040 / 51000 * 100 },
    ]);
  });

  it('falls back to NAV snapshot shares when the audit is unavailable', () => {
    expect(buildDailyPositions(null, { AAPL: 3 })).toEqual([
      { ticker: 'AAPL', shares: 3, price: null, value: null, weightPct: null },
    ]);
  });

  it('explains a no-trade day when the book already matched targets', () => {
    const aligned = record({
      final_weights: { AAPL: 0.2, MSFT: 0.2 },
      positions: { AAPL: 100, MSFT: 40 },
      execution_prices: { AAPL: 200, MSFT: 500 },
      equity_before: 100000,
      nav: 100000,
      cash: 60000,
    });
    aligned.valuation_prices = { AAPL: 200, MSFT: 500 };
    expect(describeNoTradeEvidence(aligned).join(' ')).toContain("order builder's risk-adjusted targets");
  });

  it('mirrors build_orders: sizing-mark equity divided by execution prices', () => {
    const matched = record({
      final_weights: { AAPL: 0.25 },
      positions: { AAPL: 100 },
      equity_before: 100000,
      marks: { AAPL: 200 },
      sizing_marks: { AAPL: 200 },
      execution_prices: { AAPL: 250 },
      valuation_prices: { AAPL: 300 },
      cash: 75000,
      nav: 100000,
    });
    expect(describeNoTradeEvidence(matched).join(' ')).toContain("order builder's risk-adjusted targets");

    const mismatched = record({
      final_weights: { AAPL: 0.25 },
      positions: { AAPL: 100 },
      equity_before: 100000,
      execution_prices: { AAPL: 200 },
    });
    expect(describeNoTradeEvidence(mismatched).join(' ')).not.toContain("order builder's risk-adjusted targets");
  });

  it('does not claim an order-target match when execution data is missing', () => {
    const missing = record({
      final_weights: { AAPL: 0.25 },
      positions: { AAPL: 100 },
      equity_before: 100000,
      execution_prices: { MSFT: 501 },
    });
    expect(describeNoTradeEvidence(missing).join(' ')).toContain('does not record an additional trade rationale');

    const empty = record({
      final_weights: { AAPL: 0.25 },
      positions: { AAPL: 100 },
      equity_before: 100000,
      execution_prices: {},
    });
    expect(describeNoTradeEvidence(empty).join(' ')).toContain('does not record an additional trade rationale');
  });

  it('does not invent a rationale when no orders and weights diverge', () => {
    const evidence = describeNoTradeEvidence(record({
      final_weights: { AAPL: 0.1 },
      positions: { AAPL: 100 },
      cash: 80000,
      nav: 100000,
    }));
    expect(evidence.join(' ')).toContain('does not record an additional trade rationale');
  });

  it('surfaces skips, clamps, abstentions, and unfilled orders', () => {
    const evidence = describeNoTradeEvidence(record({
      skipped: [{ ticker: 'MSFT', reason: 'no execution open' }],
      clamps: [{ limit: 'max_weight', ticker: 'AAPL', before: 0.7, after: 0.6 }],
      strategies: [{
        name: 'core', slice: 1,
        signals: [{ model_name: 'buffett', ticker: 'AAPL', date: '2026-08-14', value: 0, status: 'abstained', failure: null, reasoning: null, metadata: {} }],
        convictions: {}, weights: {},
      }],
    }));
    expect(evidence.join(' ')).toContain('Skipped MSFT: no execution open');
    expect(evidence.join(' ')).toContain('Risk clamp max_weight (AAPL)');
    expect(evidence.join(' ')).toContain('All 1 persona signals abstained or failed');
    expect(describeNoTradeEvidence(record({ orders: [{ ticker: 'AAPL', side: 'buy', quantity: 1, price: 200 }] })))
      .toEqual(['Orders were generated but no fills were recorded for this day.']);
  });

  it('filters decision reasons to traded tickers', () => {
    const reasons = buildDecisionReasons(record(), new Set(['MSFT']));
    expect(reasons).toHaveLength(1);
    expect(reasons[0]).toMatchObject({ ticker: 'MSFT', model: 'graham', reasoning: 'Valuation stretched.' });
  });
});
