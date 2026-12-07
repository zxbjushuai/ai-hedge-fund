import type {
  AuditedSignal,
  CycleRecordAudit,
  SimNavPoint,
  SimTrade,
} from '@/services/simulation-api';

export interface DailyAccountDay {
  date: string;
  nav: number;
  cash: number;
  equity: number;
  dayChangePct: number | null;
  benchmarkNav: number | null;
  positionCount: number;
  tradeCount: number;
}

export interface DailyPosition {
  ticker: string;
  shares: number;
  price: number | null;
  value: number | null;
  weightPct: number | null;
}

export interface DailyDecisionReason {
  ticker: string;
  strategy: string;
  model: string;
  value: number;
  status: AuditedSignal['status'];
  reasoning: string | null;
}

export function buildDailyAccountDays(
  navCurve: SimNavPoint[],
  trades: SimTrade[],
): DailyAccountDay[] {
  const tradeCounts = new Map<string, number>();
  for (const trade of trades) {
    tradeCounts.set(trade.date, (tradeCounts.get(trade.date) ?? 0) + 1);
  }
  const sorted = [...navCurve].sort((left, right) => left.date.localeCompare(right.date));
  return sorted.map((point, index) => {
    const previous = sorted[index - 1];
    return {
      date: point.date,
      nav: point.nav,
      cash: point.cash,
      equity: point.equity,
      dayChangePct: previous && previous.nav !== 0
        ? ((point.nav - previous.nav) / previous.nav) * 100
        : null,
      benchmarkNav: point.benchmark_nav ?? null,
      positionCount: Object.values(point.positions ?? {}).filter(shares => shares !== 0).length,
      tradeCount: tradeCounts.get(point.date) ?? 0,
    };
  });
}

export function buildDailyPositions(
  record: CycleRecordAudit | null,
  fallbackPositions?: Record<string, number>,
): DailyPosition[] {
  const sharesByTicker = record?.positions ?? fallbackPositions ?? {};
  const equity = record ? record.nav - record.cash : null;
  return Object.entries(sharesByTicker)
    .filter(([, shares]) => shares !== 0)
    .sort(([left], [right]) => left.localeCompare(right))
    .map(([ticker, shares]) => {
      const price = record
        ? record.valuation_prices[ticker] ?? record.marks[ticker] ?? record.execution_prices[ticker] ?? null
        : null;
      const value = price == null ? null : shares * price;
      return {
        ticker,
        shares,
        price,
        value,
        weightPct: value != null && equity != null && equity > 0 ? (value / equity) * 100 : null,
      };
    });
}

export function describeNoTradeEvidence(record: CycleRecordAudit | null): string[] {
  if (!record) return [];
  if (record.orders.length > 0) {
    return record.fills.length === 0
      ? ['Orders were generated but no fills were recorded for this day.']
      : [];
  }

  const evidence: string[] = [];
  for (const skip of record.skipped) {
    evidence.push(`Skipped ${skip.ticker}: ${skip.reason}`);
  }
  for (const clamp of record.clamps) {
    evidence.push(
      `Risk clamp ${clamp.limit}${clamp.ticker ? ` (${clamp.ticker})` : ''}: `
      + `${formatWeight(clamp.before)} → ${formatWeight(clamp.after)}`,
    );
  }

  const signals = record.strategies.flatMap(strategy => strategy.signals);
  if (signals.length > 0 && signals.every(signal => signal.status !== 'produced')) {
    evidence.push(`All ${signals.length} persona signals abstained or failed this cycle.`);
  }

  if (matchesOrderTargets(record)) {
    evidence.push(
      "No rebalance orders: current share counts already equal the order builder's risk-adjusted targets.",
    );
  } else {
    evidence.push('No orders were generated; the audit does not record an additional trade rationale.');
  }
  return evidence;
}

export function buildDecisionReasons(
  record: CycleRecordAudit | null,
  tickers?: Set<string>,
): DailyDecisionReason[] {
  if (!record) return [];
  const reasons: DailyDecisionReason[] = [];
  for (const strategy of record.strategies) {
    for (const signal of strategy.signals) {
      if (tickers && !tickers.has(signal.ticker)) continue;
      reasons.push({
        ticker: signal.ticker,
        strategy: strategy.name,
        model: signal.model_name,
        value: signal.value,
        status: signal.status,
        reasoning: signal.reasoning,
      });
    }
  }
  return reasons.sort((left, right) =>
    left.ticker.localeCompare(right.ticker)
    || Math.abs(right.value) - Math.abs(left.value)
    || left.model.localeCompare(right.model));
}

function matchesOrderTargets(record: CycleRecordAudit): boolean {
  if (!(record.equity_before > 0)) return false;
  const execution = record.execution_prices;
  if (!execution || !Object.keys(execution).length) return false;
  const tickers = new Set([...Object.keys(record.positions), ...Object.keys(record.final_weights)]);
  let compared = 0;
  for (const ticker of tickers) {
    const mark = execution[ticker];
    if (mark == null || mark === 0) continue;
    compared += 1;
    const targetShares = Math.trunc(
      ((record.final_weights[ticker] ?? 0) * record.equity_before) / mark,
    );
    if (targetShares !== (record.positions[ticker] ?? 0)) return false;
  }
  return compared > 0;
}

function formatWeight(value: number) {
  return `${(value * 100).toFixed(2)}%`;
}
