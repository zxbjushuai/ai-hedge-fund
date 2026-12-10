import { expect, it } from 'vitest';
import { exceedsSimulationTickerLimit, SIMULATION_TICKER_LIMIT, uniqueTickerCount } from './simulation-limits';

it('accepts exactly the simulation limit and rejects one more unique ticker', () => {
  const atLimit = Array.from({ length: SIMULATION_TICKER_LIMIT }, (_, index) => `T${index}`);
  expect(uniqueTickerCount([...atLimit, 't0'])).toBe(SIMULATION_TICKER_LIMIT);
  expect(exceedsSimulationTickerLimit(atLimit)).toBe(false);
  expect(exceedsSimulationTickerLimit(atLimit, ['EXTRA'])).toBe(true);
});
