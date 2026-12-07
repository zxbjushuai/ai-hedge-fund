import { useEffect, useMemo, useState } from 'react';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { cn } from '@/lib/utils';
import {
  buildDailyAccountDays,
  buildDailyPositions,
  buildDecisionReasons,
  describeNoTradeEvidence,
} from '@/lib/daily-account';
import {
  simulationApi,
  type CycleAuditDetail,
  type SimNavPoint,
  type SimTrade,
} from '@/services/simulation-api';

interface Props {
  simId: number;
  navCurve: SimNavPoint[];
  trades: SimTrade[];
  auditAvailable: boolean;
}

export function DailyAccountReport({ simId, navCurve, trades, auditAvailable }: Props) {
  const days = useMemo(() => buildDailyAccountDays(navCurve, trades), [navCurve, trades]);
  const firstDate = days[0]?.date ?? '';
  const [selectedDate, setSelectedDate] = useState(() => days[days.length - 1]?.date ?? '');
  const [cycle, setCycle] = useState<CycleAuditDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [retryKey, setRetryKey] = useState(0);

  useEffect(() => {
    if (!days.length) {
      setSelectedDate('');
      return;
    }
    if (!days.some(day => day.date === selectedDate)) {
      setSelectedDate(days[days.length - 1].date);
    }
  }, [days, selectedDate]);

  useEffect(() => {
    if (!auditAvailable || !selectedDate || selectedDate === firstDate) {
      setCycle(null);
      setLoading(false);
      setError('');
      return;
    }
    let cancelled = false;
    setLoading(true);
    setError('');
    setCycle(null);
    simulationApi.listCycleAudits(simId, { execution_date: selectedDate })
      .then(async response => {
        const summary = response.items[0];
        return summary ? simulationApi.getCycleAudit(simId, summary.id) : null;
      })
      .then(detail => {
        if (!cancelled) setCycle(detail);
      })
      .catch(err => {
        if (!cancelled) setError(err instanceof Error ? err.message : 'Failed to load daily audit');
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [auditAvailable, firstDate, retryKey, selectedDate, simId]);

  if (!days.length) {
    return (
      <Card>
        <CardHeader><CardTitle>Daily account report</CardTitle></CardHeader>
        <CardContent className="text-sm text-muted-foreground">
          No valuation days are recorded for this run yet.
        </CardContent>
      </Card>
    );
  }

  const selectedIndex = days.findIndex(day => day.date === selectedDate);
  const day = days[selectedIndex] ?? days[days.length - 1];
  const openingSnapshot = selectedIndex === 0;
  const previous = selectedIndex > 0 ? days[selectedIndex - 1] : null;
  const next = selectedIndex >= 0 && selectedIndex < days.length - 1 ? days[selectedIndex + 1] : null;
  const snapshot = navCurve.find(point => point.date === day.date);
  const dayTrades = trades.filter(trade => trade.date === day.date);
  const activeCycle = cycle && cycle.execution_date === day.date ? cycle : null;
  const record = activeCycle?.record ?? null;
  const positions = buildDailyPositions(record, snapshot?.positions);
  const tradedTickers = new Set(dayTrades.map(trade => trade.ticker));
  const allReasons = buildDecisionReasons(record, dayTrades.length ? tradedTickers : undefined);
  const reasons = allReasons.filter(reason => reason.status === 'produced'
    && (dayTrades.length > 0 || Math.abs(reason.value) >= 0.5));
  const nonProduced = allReasons.filter(reason => reason.status !== 'produced');
  const evidence = describeNoTradeEvidence(record);

  return (
    <Card>
      <CardHeader>
        <CardTitle>Daily account report</CardTitle>
      </CardHeader>
      <CardContent className="space-y-4">
        <div className="flex flex-wrap items-end gap-2">
          <Button variant="outline" size="sm" disabled={!previous}
            onClick={() => previous && setSelectedDate(previous.date)}>
            Previous day
          </Button>
          <label className="text-sm">
            Account date
            <select
              aria-label="Account date"
              className="ml-2 h-9 rounded-md border border-border bg-transparent px-2 text-sm"
              value={day.date}
              onChange={event => setSelectedDate(event.target.value)}
            >
              {days.map((item, index) => (
                <option key={item.date} value={item.date}>
                  {item.date}{index === 0 ? ' (opening)' : ''}
                </option>
              ))}
            </select>
          </label>
          <Button variant="outline" size="sm" disabled={!next}
            onClick={() => next && setSelectedDate(next.date)}>
            Next day
          </Button>
          <span className="ml-auto text-sm text-muted-foreground">
            {selectedIndex + 1} of {days.length} valuation days
          </span>
        </div>

        <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
          <DayMetric label="Account value" value={formatCurrency(day.nav)} />
          <DayMetric label="Cash" value={formatCurrency(day.cash)} />
          <DayMetric label="Invested equity" value={formatCurrency(day.equity)} />
          <DayMetric
            label="Day change"
            value={day.dayChangePct == null ? '—' : `${day.dayChangePct.toFixed(2)}%`}
            tone={day.dayChangePct == null ? undefined : day.dayChangePct >= 0}
          />
        </div>

        <p className="text-sm text-muted-foreground">
          {activeCycle
            ? `Signal ${activeCycle.signal_date} → execution ${activeCycle.execution_date}. Valuation uses the execution-day close.`
            : openingSnapshot
              ? 'Opening account snapshot carried into this run before the first cycle.'
              : loading
                ? 'Loading cycle dates and decision audit…'
                : 'Signal, execution, and valuation dates are unavailable for this day.'}
        </p>

        {!auditAvailable && (
          <p className="text-sm text-amber-600">
            This run predates cycle auditing. Account value, cash, positions, and fills remain available; decision reasons are not recorded.
          </p>
        )}
        {error && (
          <p role="alert" className="text-sm text-red-500">
            Daily audit unavailable: {error}
            <Button variant="outline" size="sm" className="ml-2"
              onClick={() => setRetryKey(value => value + 1)}>
              Retry daily audit
            </Button>
          </p>
        )}
        {!loading && !error && auditAvailable && !activeCycle && (
          <p className="text-sm text-muted-foreground">
            No cycle audit record matches this valuation date.
          </p>
        )}

        <section>
          <h4 className="mb-2 font-semibold">{openingSnapshot ? 'Opening positions' : 'Positions at close'}</h4>
          {positions.length ? (
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead><tr className="border-b text-left text-muted-foreground">
                  <th className="py-2">Ticker</th>
                  <th className="text-right">Shares</th>
                  <th className="text-right">Valuation</th>
                  <th className="text-right">Value</th>
                  <th className="text-right">Weight</th>
                </tr></thead>
                <tbody>{positions.map(position => (
                  <tr key={position.ticker} className="border-b">
                    <td className="py-1.5 font-mono">{position.ticker}</td>
                    <td className="text-right">{position.shares}</td>
                    <td className="text-right">{formatPrice(position.price)}</td>
                    <td className="text-right">{position.value == null ? '—' : formatCurrency(position.value)}</td>
                    <td className="text-right">{position.weightPct == null ? '—' : `${position.weightPct.toFixed(2)}%`}</td>
                  </tr>
                ))}</tbody>
              </table>
            </div>
          ) : <p className="text-sm text-muted-foreground">No open positions at close.</p>}
        </section>

        <section>
          <h4 className="mb-2 font-semibold">Orders and fills</h4>
          {record?.orders.length ? (
            <div className="space-y-1 text-sm">
              {record.orders.map((order, index) => (
                <p key={`order-${index}`}>
                  Order: {order.side.toUpperCase()} {order.quantity} {order.ticker} @ {formatPrice(order.price)}
                </p>
              ))}
            </div>
          ) : null}
          {dayTrades.length ? (
            <div className="mt-2 overflow-x-auto">
              <table className="w-full text-sm">
                <thead><tr className="border-b text-left text-muted-foreground">
                  <th className="py-2">Ticker</th>
                  <th className="text-right">Side</th>
                  <th className="text-right">Qty</th>
                  <th className="text-right">Price</th>
                  <th className="text-right">Fee</th>
                  <th className="text-right">Total</th>
                </tr></thead>
                <tbody>{dayTrades.map(trade => (
                  <tr key={trade.id} className="border-b">
                    <td className="py-1.5 font-mono">{trade.ticker}</td>
                    <td className={cn('text-right font-semibold', trade.side === 'BUY' ? 'text-green-600' : 'text-red-500')}>
                      {trade.side}
                    </td>
                    <td className="text-right">{trade.quantity}</td>
                    <td className="text-right">{formatPrice(trade.price)}</td>
                    <td className="text-right">{formatCurrency(trade.fee)}</td>
                    <td className="text-right">{formatCurrency(trade.total_amount)}</td>
                  </tr>
                ))}</tbody>
              </table>
            </div>
          ) : record ? (
            <div className="mt-2 space-y-1 text-sm text-muted-foreground">
              {evidence.length
                ? evidence.map((item, index) => <p key={`evidence-${index}`}>{item}</p>)
                : <p>No orders or fills were recorded in the cycle audit for this day.</p>}
            </div>
          ) : (
            <p className="mt-2 text-sm text-muted-foreground">
              {openingSnapshot ? 'No trading cycle executes on the opening snapshot.'
                : loading ? 'Loading order data…'
                  : auditAvailable ? 'Order data unavailable for this day.' : 'Order data is not recorded for this run.'}
            </p>
          )}
        </section>

        <section>
          <h4 className="mb-2 font-semibold">
            {dayTrades.length ? 'Decision reasons for traded tickers' : 'High-conviction signals considered'}
          </h4>
          {reasons.length ? (
            <div className="max-h-72 space-y-2 overflow-y-auto">
              {reasons.map((reason, index) => (
                <div key={`${reason.ticker}-${reason.strategy}-${reason.model}-${index}`} className="rounded-md border p-3 text-sm">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-mono font-medium">{reason.ticker}</span>
                    <span>{reason.strategy}/{reason.model}</span>
                    <span className="text-muted-foreground">conviction {reason.value.toFixed(3)}</span>
                  </div>
                  {reason.reasoning && <p className="mt-1 text-muted-foreground">{reason.reasoning}</p>}
                </div>
              ))}
            </div>
          ) : (
            <p className="text-sm text-muted-foreground">
              {openingSnapshot ? 'No signals are evaluated on the opening snapshot.'
                : loading ? 'Loading recorded decision reasons…'
                  : auditAvailable ? 'No matching produced signals for this day.' : 'Decision reasons are not recorded for this run.'}
            </p>
          )}
          {nonProduced.length > 0 && (
            <p className="mt-2 text-sm text-muted-foreground">
              {nonProduced.length} persona signal{nonProduced.length === 1 ? '' : 's'} abstained or failed
              this cycle and {nonProduced.length === 1 ? 'is' : 'are'} not shown as trade reasons.
            </p>
          )}
        </section>
      </CardContent>
    </Card>
  );
}

function DayMetric({ label, value, tone }: { label: string; value: string; tone?: boolean }) {
  return (
    <Card>
      <CardContent className="p-4">
        <p className="text-xs text-muted-foreground">{label}</p>
        <p className={cn('mt-0.5 text-lg font-bold', tone === true && 'text-green-600', tone === false && 'text-red-500')}>
          {value}
        </p>
      </CardContent>
    </Card>
  );
}

function formatCurrency(value: number) {
  return value.toLocaleString(undefined, { style: 'currency', currency: 'USD' });
}

function formatPrice(value: number | null) {
  return value == null ? '—' : `$${value.toFixed(2)}`;
}
