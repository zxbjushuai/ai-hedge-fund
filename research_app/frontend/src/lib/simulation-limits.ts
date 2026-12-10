export const SIMULATION_TICKER_LIMIT = 100;

function normalize(tickers: string[]) {
  return tickers.map(ticker => ticker.trim().toUpperCase()).filter(Boolean);
}

export function uniqueTickerCount(tickers: string[]) {
  return new Set(normalize(tickers)).size;
}

export function exceedsSimulationTickerLimit(selected: string[], additions: string[] = []) {
  return new Set([...normalize(selected), ...normalize(additions)]).size > SIMULATION_TICKER_LIMIT;
}
