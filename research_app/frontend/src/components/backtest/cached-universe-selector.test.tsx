import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { simulationApi, type CachedSecurityItem } from '@/services/simulation-api';
import { CachedUniverseSelector } from './cached-universe-selector';

const item = (ticker: string): CachedSecurityItem => ({
  ticker, name: `${ticker} company`, exchange: 'NYSE', asset_type: 'equity',
  latest_close: 10, latest_adjusted_close: 10, latest_volume: 1, latest_date: '2024-01-10',
  prices: { min: '2024-01-10', max: '2024-01-10', count: 1, price_modes: ['raw'] },
  metrics: null, earnings: null,
});

afterEach(cleanup);

it('shows capacity and prevents adding beyond the simulation ticker limit', async () => {
  vi.spyOn(simulationApi, 'listCachedSecurities').mockResolvedValue({
    items: [item('NEW')], total: 1, page: 1, page_size: 10,
  });
  vi.spyOn(simulationApi, 'listUniverses').mockResolvedValue({ universes: [] });
  const selected = Array.from({ length: 100 }, (_, index) => `T${index}`);

  render(<CachedUniverseSelector
    selected={selected}
    onChange={vi.fn()}
    inventory={Object.fromEntries(selected.map(ticker => [ticker, item(ticker)]))}
    revision={0}
    disabled={false}
    onData={vi.fn()}
  />);

  const checkbox = await screen.findByLabelText('Select NEW') as HTMLInputElement;
  expect(screen.getByText('100 / 100 selected securities')).toBeTruthy();
  expect(checkbox.disabled).toBe(true);
  expect((screen.getByRole('button', { name: 'Select page' }) as HTMLButtonElement).disabled).toBe(true);
});
