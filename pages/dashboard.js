import { decimal, forecastRows, loadFeed, paperBooks, percent, publicationAge, returnTies,
  signedReturn } from './dashboard-data.js';

const dateTime = new Intl.DateTimeFormat('en-US', { dateStyle: 'medium', timeStyle: 'short', timeZone: 'UTC' });
const currency = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });
const BOOK_LABELS = new Map([['spy', 'SPY benchmark'], ['cash', 'Cash benchmark'],
  ['momentum_20', '20-day momentum'], ['v3_long', 'Predictor v3 long']]);

function node(tag, content, className) {
  const el = document.createElement(tag);
  if (content !== undefined) el.textContent = content;
  if (className) el.className = className;
  return el;
}

function time(iso) {
  const date = new Date(iso ?? '');
  if (Number.isNaN(+date)) return node('span', 'Timestamp unavailable');
  const el = node('time', `${dateTime.format(date)} UTC`);
  el.dateTime = date.toISOString();
  return el;
}

function table(headers, rows, title) {
  const wrap = node('div', undefined, 'scroll');
  wrap.tabIndex = 0;
  wrap.setAttribute('role', 'region');
  wrap.setAttribute('aria-label', title);
  const body = node('tbody');
  const tbl = node('table');
  const head = tbl.createTHead().insertRow();
  for (const label of headers) {
    const th = node('th', label);
    th.scope = 'col';
    head.append(th);
  }
  for (const row of rows) {
    const tr = node('tr');
    for (const [i, value] of row.entries()) {
      const cell = node(i === 0 ? 'th' : 'td');
      if (i === 0) cell.scope = 'row';
      cell.append(value);
      tr.append(cell);
    }
    body.append(tr);
  }
  tbl.append(body);
  wrap.append(tbl);
  return wrap;
}

function renderFreshness(paper, darwin) {
  const spot = document.getElementById('freshness');
  const age = publicationAge(paper?.latest?.generated_at, 5);
  const darwinAge = publicationAge(darwin?.at, 14);
  spot.dataset.stale = String(age?.stale ?? false);
  const status = node('strong', age?.stale ? 'Daily data may be stale' : 'Latest published research');
  const p = node('p', 'Daily lab: ');
  p.append(...(age ? [time(paper.latest.generated_at)] : ['not published']));
  const d = node('p', 'Darwin: ');
  d.append(...(darwinAge ? [time(darwin.at), darwinAge.stale ? ' · may be stale' : ''] : ['not published']));
  const session = paper?.latest?.session;
  spot.replaceChildren(status, p, d, ...(session ? [node('p', `Forecast input session: ${session}`)] : []));
}

function renderForecasts(paper, failed) {
  const root = document.getElementById('forecast-content');
  const rows = forecastRows(paper);
  if (!rows.length) {
    root.replaceChildren(node('p', failed ? 'Forecast data could not be loaded. Try again later.'
      : 'No forecasts have been published yet.', 'empty'));
    return;
  }
  const { distinct, total } = returnTies(rows);
  const overlay = paper.latest.overlays === 'zero_imputed' ? ' The daily lab fills legacy overlay inputs with zero.' : '';
  const notes = [];
  if (distinct < total) {
    notes.push(node('p', `The return model produced ${distinct} distinct estimates across ${total} tickers. Ties are shown as published; they do not imply equal odds.${overlay}`, 'notice'));
  }
  root.replaceChildren(...notes, table(
    ['Ticker', 'Up', 'Down or flat', 'Expected return'],
    rows.map(row => [node('span', row.symbol), node('span', percent(row.up), 'up'),
      node('span', percent(row.down), 'down'), signedReturn(row.estimate)]),
    'Next-session forecasts',
  ));
}

function renderPaper(paper, failed) {
  const root = document.getElementById('paper-content');
  const books = paperBooks(paper);
  if (!books.length) {
    root.replaceChildren(node('p', failed ? 'The paper ledger could not be loaded. Try again later.'
      : 'No paper books have been published yet.', 'empty'));
    return;
  }
  const list = node('ul', undefined, 'books');
  for (const book of books) {
    const label = BOOK_LABELS.get(book.id) ?? book.id.replace('darwin:', 'Darwin · ');
    const li = node('li');
    li.dataset.reference = String(book.reference);
    li.append(node('span', label, 'book-label'), node('strong', currency.format(book.equity), 'book-value'),
      node('span', book.issued ? 'Latest signal issued' : 'No latest signal', 'book-label'));
    list.append(li);
  }
  const last = paper.ledger?.at(-1);
  root.replaceChildren(list, node('p', last ? `${paper.ledger.length} settled sessions · last execution: ${last.execution_session}`
    : 'No sessions have settled yet. The balances shown are starting equity, not returns.', 'notice'));
}

function renderDarwin(darwin, history, darwinFailed, historyFailed) {
  const root = document.getElementById('darwin-content');
  const cards = [];
  if (darwin) {
    const scope = darwin.mode === 'research_only' ? ' · research-only sample' : '';
    cards.push(node('p',
      `Generation ${darwin.generation} · ${darwin.trials} cumulative trials · ${Object.keys(darwin.active ?? {}).length} forward books${scope}`,
      'notice'));
    const leaders = Array.isArray(darwin.leaders) ? darwin.leaders : [];
    if (leaders.length) {
      cards.push(table(['Model', 'Genome', 'Net Sharpe', 'Deflated Sharpe', 'Fitness'],
        leaders.map(row => [row.genome.family, row.id, decimal(row.metrics?.sharpe),
          percent(row.metrics?.dsr), decimal(row.fitness)]), 'Darwin leaderboard'));
    } else {
      cards.push(node('p', 'No model ranked in the latest generation.', 'empty'));
    }
  } else {
    cards.push(node('p', darwinFailed ? 'Darwin results could not be loaded. Try again later.'
      : 'The first Darwin generation has not been published yet. The paper lab can run independently.', 'empty'));
  }
  if (Array.isArray(history) && history.length) {
    cards.push(node('h3', 'Generation history'), table(
      ['Generation', 'Published (UTC)', 'Trials', 'Leader', 'Fitness'],
      history.slice().reverse().map(row => [String(row.generation), time(row.at), String(row.trials),
        row.leader ?? '—', decimal(row.fitness)]), 'Darwin generation history'));
  } else if (historyFailed) {
    cards.push(node('p', 'Generation history could not be loaded.', 'empty'));
  }
  root.replaceChildren(...cards);
}

const [paper, darwin, history] = await Promise.allSettled(['paper', 'darwin', 'generations'].map(file => loadFeed(file)));
renderFreshness(paper.value, darwin.value);
renderForecasts(paper.value, paper.status === 'rejected');
renderPaper(paper.value, paper.status === 'rejected');
renderDarwin(darwin.value, history.value, darwin.status === 'rejected', history.status === 'rejected');
