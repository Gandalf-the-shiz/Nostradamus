const STARTING_EQUITY = 20;
const PERCENT = new Intl.NumberFormat('en-US', { style: 'percent', maximumFractionDigits: 2 });

export const percent = value => Number.isFinite(value) ? PERCENT.format(value) : '—';
export const decimal = value => Number.isFinite(value) ? value.toFixed(3) : '—';
export const signedReturn = value => Number.isFinite(value)
  ? `${value > 0 ? '+' : ''}${(value * 100).toFixed(3)}%` : '—';

export async function loadFeed(file, fetcher = fetch) {
  const response = await fetcher(new URL(`./data/lab/${file}.json`, import.meta.url), { cache: 'no-cache' });
  if (!response.ok) throw new Error(`Dashboard feed unavailable: ${file}`);
  return response.json();
}

export function forecastRows(paper) {
  const rows = Array.isArray(paper?.latest?.predictions) ? paper.latest.predictions : [];
  return rows.filter(row => typeof row?.symbol === 'string' && Number.isFinite(row.pred_proba_up)
    && row.pred_proba_up >= 0 && row.pred_proba_up <= 1).map(row => ({
    symbol: row.symbol, up: row.pred_proba_up, down: 1 - row.pred_proba_up, estimate: row.pred_ret,
  }));
}

export function returnTies(rows) {
  const estimates = rows.map(row => row.estimate).filter(Number.isFinite);
  return { total: estimates.length, distinct: new Set(estimates).size };
}

export function paperBooks(paper) {
  if (paper?.mode !== 'paper' || paper.orders_enabled !== false || !paper.latest) return [];
  const equity = paper.equity ?? {};
  const picks = paper.latest.picks ?? {};
  const active = new Set([...Object.keys(picks), ...Object.keys(equity)]);
  return [...active].sort().map(id => ({
    id, equity: Number.isFinite(equity[id]) ? equity[id] : STARTING_EQUITY,
    issued: Object.hasOwn(picks, id),
    reference: id === 'spy' || id === 'cash',
  })).sort((a, b) => Number(a.reference) - Number(b.reference));
}

export function publicationAge(timestamp, maxDays, now = Date.now()) {
  const date = new Date(timestamp ?? '');
  return Number.isNaN(+date) ? null : { date, stale: now - +date > maxDays * 86_400_000 };
}
