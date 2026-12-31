const assert = require('node:assert/strict');
const { test } = require('node:test');

test('forecast rows distinguish directional probability from tied return estimates', async () => {
  const { forecastRows, returnTies, signedReturn } = await import('../pages/dashboard-data.js');
  const estimate = 0.00048752012976344963;
  const rows = forecastRows({ latest: { predictions: [
    { symbol: 'AMZN', pred_proba_up: 0.52, pred_ret: estimate },
    { symbol: 'MSFT', pred_proba_up: 0.51, pred_ret: estimate },
    { symbol: 'SPY', pred_proba_up: 0.505, pred_ret: 0.0005410895 },
    { symbol: 'BOGUS', pred_proba_up: null, pred_ret: estimate },
  ] } });
  assert.deepEqual(rows.map(r => [r.symbol, r.up, r.down]), [
    ['AMZN', 0.52, 0.48], ['MSFT', 0.51, 0.49], ['SPY', 0.505, 0.495],
  ]);
  assert.deepEqual(returnTies(rows), { total: 3, distinct: 2 });
  assert.equal(signedReturn(rows[0].estimate), '+0.049%');
  assert.equal(signedReturn(rows[2].estimate), '+0.054%');
});

test('paper books show the real starting and settled equity without inventing forward results', async () => {
  const { paperBooks, publicationAge } = await import('../pages/dashboard-data.js');
  const paper = { mode: 'paper', orders_enabled: false, latest: { picks: { spy: ['SPY'], cash: [], v3_long: [] } },
    equity: { spy: 20.3, v3_long: 19.7, 'darwin:retired': 21 } };
  assert.deepEqual(paperBooks(paper).map(b => [b.id, b.equity, b.reference, b.issued]), [
    ['darwin:retired', 21, false, false], ['v3_long', 19.7, false, true],
    ['cash', 20, true, true], ['spy', 20.3, true, true],
  ]);
  assert.deepEqual(paperBooks({ ...paper, mode: 'offline_smoke' }), []);
  assert.equal(publicationAge('2026-12-20T22:00Z', 5, +new Date('2026-12-26T22:00Z')).stale, true);
  assert.equal(publicationAge(null, 5), null);
});

test('feed loads use same-directory URLs and reject errors independently', async () => {
  const { loadFeed } = await import('../pages/dashboard-data.js');
  const calls = [];
  const fetcher = async (url, options) => {
    calls.push([url.pathname, options.cache]);
    return url.pathname.endsWith('/paper.json') ? { ok: true, json: async () => ({ mode: 'paper' }) } : { ok: false };
  };
  const [paper, darwin] = await Promise.allSettled(['paper', 'darwin'].map(file => loadFeed(file, fetcher)));
  assert.equal(paper.value.mode, 'paper');
  assert.equal(darwin.status, 'rejected');
  assert.deepEqual(calls.map(([path, cache]) => [path.split('/').slice(-4).join('/'), cache]), [
    ['pages/data/lab/paper.json', 'no-cache'], ['pages/data/lab/darwin.json', 'no-cache'],
  ]);
});
