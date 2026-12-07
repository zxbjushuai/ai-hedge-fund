import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { DailyAccountReport } from './daily-account-report';
import {
  simulationApi,
  type CycleAuditDetail,
  type CycleAuditSummary,
  type CycleRecordAudit,
  type SimNavPoint,
  type SimTrade,
} from '@/services/simulation-api';

const navCurve: SimNavPoint[] = [
  { date: '2026-08-14', nav: 100000, cash: 60000, equity: 40000, benchmark_nav: 100000, positions: { AAPL: 100 } },
  { date: '2026-08-17', nav: 101000, cash: 50000, equity: 51000, benchmark_nav: 100500, positions: { AAPL: 100, MSFT: 20 } },
];
const trades: SimTrade[] = [
  { id: 1, date: '2026-08-17', ticker: 'MSFT', side: 'BUY', quantity: 20, price: 500, fee: 1, total_amount: 10001 },
];
const noTradeCurve: SimNavPoint[] = [
  ...navCurve,
  { date: '2026-08-18', nav: 100500, cash: 60000, equity: 40500, benchmark_nav: 100700, positions: { AAPL: 200 } },
];

function summary(executionDate: string, id: number): CycleAuditSummary {
  return {
    id,
    sim_run_id: 7,
    cycle_number: id,
    signal_date: executionDate === '2026-08-14' ? '2026-08-12' : '2026-08-14',
    execution_date: executionDate,
    status: 'completed',
    universe: ['AAPL', 'MSFT'],
    error_category: null,
    error_message: null,
    cash: 50000,
    nav: 101000,
    tickers: [],
  };
}

function record(executionDate: string, overrides: Partial<CycleRecordAudit> = {}): CycleRecordAudit {
  return {
    fund: 'test',
    as_of: executionDate === '2026-08-14' ? '2026-08-12' : '2026-08-14',
    execution_date: executionDate,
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
        { model_name: 'pead', ticker: 'MSFT', date: '2026-08-14', value: 0, status: 'abstained', failure: null, reasoning: 'Insufficient history.', metadata: {} },
      ],
      convictions: { AAPL: 0.8, MSFT: -0.4 },
      weights: { AAPL: 0.6, MSFT: -0.2 },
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

beforeEach(() => {
  vi.spyOn(simulationApi, 'listCycleAudits').mockImplementation(async (_simId, filters) => ({
    sim_run_id: 7,
    audit_available: true,
    items: [summary(filters?.execution_date || '', 1)],
    limit: 100,
    offset: 0,
  }));
  vi.spyOn(simulationApi, 'getCycleAudit').mockImplementation(async (_simId, cycleId) => ({
    ...summary(cycleId === 1 ? '2026-08-17' : '2026-08-14', cycleId),
    record: record(cycleId === 1 ? '2026-08-17' : '2026-08-14'),
  }) as CycleAuditDetail);
});
afterEach(cleanup);

it('shows the latest account day, positions, fills, and recorded trade reasons', async () => {
  render(<DailyAccountReport simId={7} navCurve={navCurve} trades={trades} auditAvailable />);

  await screen.findByText('Decision reasons for traded tickers');
  expect(simulationApi.listCycleAudits).toHaveBeenCalledWith(7, { execution_date: '2026-08-17' });
  expect(screen.getByText('$101,000.00')).toBeTruthy();
  expect(screen.getByText('$50,000.00')).toBeTruthy();
  expect(screen.getByText('$20,200.00')).toBeTruthy();
  expect(screen.getByText('Valuation stretched.')).toBeTruthy();
  expect(screen.queryByText('Insufficient history.')).toBeNull();
  expect(screen.getByText(/1 persona signal abstained or failed this cycle/)).toBeTruthy();
  expect(screen.getByText('BUY')).toBeTruthy();
  expect(screen.getByText('Signal 2026-08-14 → execution 2026-08-17. Valuation uses the execution-day close.')).toBeTruthy();
});

it('renders recorded no-trade evidence on a later valuation day', async () => {
  vi.mocked(simulationApi.listCycleAudits).mockResolvedValue({
    sim_run_id: 7,
    audit_available: true,
    items: [summary('2026-08-18', 2)],
    limit: 100,
    offset: 0,
  });
  vi.mocked(simulationApi.getCycleAudit).mockResolvedValue({
    ...summary('2026-08-18', 2),
    record: record('2026-08-18', {
      strategies: [{
        name: 'core', slice: 1,
        signals: [{ model_name: 'buffett', ticker: 'AAPL', date: '2026-08-17', value: 0.2, status: 'produced', failure: null, reasoning: 'Fair value.', metadata: {} }],
        convictions: { AAPL: 0.2 }, weights: { AAPL: 0.2 },
      }],
      positions: { AAPL: 200 },
      final_weights: { AAPL: 0.4 },
      execution_prices: { AAPL: 200 },
      equity_before: 100000,
      valuation_prices: { AAPL: 200 },
      cash: 60000,
      nav: 100000,
    }),
  } as CycleAuditDetail);

  render(<DailyAccountReport simId={7} navCurve={noTradeCurve} trades={trades} auditAvailable />);

  await screen.findByText("No rebalance orders: current share counts already equal the order builder's risk-adjusted targets.");
  expect(simulationApi.listCycleAudits).toHaveBeenCalledWith(7, { execution_date: '2026-08-18' });
  expect(screen.getByText('High-conviction signals considered')).toBeTruthy();
  expect(screen.queryByText('BUY')).toBeNull();
});

it('labels the first snapshot as opening and does not fetch a cycle for it', async () => {
  render(<DailyAccountReport simId={7} navCurve={navCurve} trades={[]} auditAvailable />);
  await screen.findByText('High-conviction signals considered');
  expect(simulationApi.listCycleAudits).toHaveBeenCalledTimes(1);

  fireEvent.click(screen.getByRole('button', { name: 'Previous day' }));

  await screen.findByText('Opening positions');
  expect(screen.getByText('Opening account snapshot carried into this run before the first cycle.')).toBeTruthy();
  expect(screen.getByText('No trading cycle executes on the opening snapshot.')).toBeTruthy();
  expect(screen.getByText('No signals are evaluated on the opening snapshot.')).toBeTruthy();
  expect(simulationApi.listCycleAudits).toHaveBeenCalledTimes(1);
});

it('keeps account values available but does not claim missing orders without an audit', () => {
  render(<DailyAccountReport simId={7} navCurve={navCurve} trades={[]} auditAvailable={false} />);
  expect(screen.getByText(/This run predates cycle auditing/)).toBeTruthy();
  expect(simulationApi.listCycleAudits).not.toHaveBeenCalled();
  expect(screen.getByText('$101,000.00')).toBeTruthy();
  expect(screen.getByText('Order data is not recorded for this run.')).toBeTruthy();
  expect(screen.queryByText(/No orders or fills were recorded/)).toBeNull();
});

it('distinguishes a failed audit fetch from a recorded no-order day and retries', async () => {
  vi.mocked(simulationApi.listCycleAudits).mockRejectedValueOnce(new Error('audit offline'));
  render(<DailyAccountReport simId={7} navCurve={navCurve} trades={[]} auditAvailable />);

  await screen.findByText(/Daily audit unavailable: audit offline/);
  expect(screen.getByText('Order data unavailable for this day.')).toBeTruthy();
  expect(screen.queryByText(/No orders or fills were recorded/)).toBeNull();

  fireEvent.click(screen.getByRole('button', { name: 'Retry daily audit' }));
  await screen.findByText(/No orders were generated; the audit does not record an additional trade rationale/);
  expect(screen.queryByText(/Daily audit unavailable/)).toBeNull();
});
