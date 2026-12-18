'use strict';

// Diagnostic only. The dashboard owns the read-only Cloudflare session; this
// process never refreshes tokens, returns credentials, or writes market data.
const path = require('node:path');
const { existsSync } = require('node:fs');

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const et = new Intl.DateTimeFormat('en-CA', {
  timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit'
});
function sessionDate(value) {
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return null;
  const parts = Object.fromEntries(et.formatToParts(date).map(p => [p.type, p.value]));
  return `${parts.year}-${parts.month}-${parts.day}`;
}

function createRequester(loadSession, request = fetch, pause = sleep) {
  let calls = 0;
  async function get(route, stage) {
    for (let attempt = 0; attempt < 2; attempt++) {
      // Match the earlier small, serial diagnostic: not the live quote budget.
      await pause(1000);
      const session = await loadSession();
      const base = new URL(session.api_server);
      if (base.protocol !== 'https:' || !base.hostname.endsWith('.questrade.com') ||
          session.expires_at <= Date.now() + 5000) throw new Error('Invalid Questrade session');
      calls++;
      const response = await request(base.origin + '/v1/' + route, {
        headers: { Authorization: 'Bearer ' + session.access_token },
        redirect: 'error', signal: AbortSignal.timeout(10000)
      });
      if (response.status === 401 && attempt === 0) {
        loadSession.invalidate(session);
        continue;
      }
      if (!response.ok) throw Object.assign(new Error('Questrade HTTP error'), {
        status: response.status, stage
      });
      return response.json();
    }
  }
  return { get, count: () => calls };
}

function normalizeCandles(candles, first, last) {
  const rows = new Map();
  let duplicates = 0, badClose = 0, badOHLC = 0, badVolume = 0;
  const positive = n => typeof n === 'number' && Number.isFinite(n) && n > 0;
  for (const c of candles) {
    const date = sessionDate(c.start);
    if (!date || date < first || date > last) continue;
    if (!positive(c.close)) { badClose++; continue; }
    const volume = typeof c.volume === 'number' && Number.isFinite(c.volume) && c.volume >= 0 ? c.volume : null;
    const row = { date, close: c.close, open: positive(c.open) ? c.open : null,
      high: positive(c.high) ? c.high : null, low: positive(c.low) ? c.low : null, volume };
    if (row.open === null || row.high === null || row.low === null ||
        row.high < Math.max(row.open, row.close) || row.low > Math.min(row.open, row.close)) badOHLC++;
    if (volume === null) badVolume++;
    if (rows.has(date)) duplicates++;
    rows.set(date, row);
  }
  return { rows: [...rows.values()].sort((a,b) => a.date.localeCompare(b.date)),
    duplicates, badClose, badOHLC, badVolume };
}

async function collect(qt, symbols, first, last, progress = () => {}) {
  const result = { symbols: {}, errors: {}, requests: 0, fatal: null };
  const startTime = new Date(`${first}T00:00:00Z`);
  const after = new Date(`${last}T12:00:00Z`);
  after.setUTCDate(after.getUTCDate() + 1);
  const endTime = new Date(Math.min(Date.now(), after.getTime()));
  try {
    const lookup = await qt.get('symbols?names=' + symbols.map(encodeURIComponent).join(','), 'symbol lookup');
    const ids = new Map((lookup.symbols || []).filter(s => symbols.includes(s.symbol) &&
      Number.isInteger(s.symbolId)).map(s => [s.symbol, s.symbolId]));
    for (const [i, symbol] of symbols.entries()) {
      const id = ids.get(symbol);
      if (!id) { result.errors[symbol] = 'symbol unavailable'; continue; }
      progress(`[${i+1}/${symbols.length}] Questrade ${symbol}`);
      try {
        const params = new URLSearchParams({ startTime: startTime.toISOString(),
          endTime: endTime.toISOString(), interval: 'OneDay' });
        const body = await qt.get(`markets/candles/${id}?${params}`, `${symbol} candles`);
        if (!Array.isArray(body.candles)) { result.errors[symbol] = 'invalid candle response'; continue; }
        result.symbols[symbol] = normalizeCandles(body.candles, first, last);
      } catch (error) {
        // Stop upstream work on throttling, auth, transport or server trouble.
        if (!error.status || [401,403,429].includes(error.status) || error.status >= 500) throw error;
        result.errors[symbol] = `HTTP ${error.status}`;
      }
    }
  } catch (error) {
    // Never emit raw request errors, session bodies or headers.
    const known = ['Windows encryption unavailable', 'KV unavailable', 'Waiting for cloud refresh', 'Invalid Questrade session', 'Invalid session'];
    const kvStatus = /^KV read failed \(HTTP (\d{3})\)$/.exec(error.message || '');
    result.fatal = error.status ? `${error.stage || 'Questrade'}: HTTP ${error.status}` :
      kvStatus ? `Cloudflare KV: HTTP ${kvStatus[1]}` : known.includes(error.message) ? error.message :
        'Cloud session or Questrade request unavailable';
  }
  result.requests = qt.count();
  return result;
}

async function main() {
  const [dashboard, first, last, ...symbols] = process.argv.slice(2);
  const isoDate = /^\d{4}-\d{2}-\d{2}$/;
  if (!dashboard || !isoDate.test(first || '') || !isoDate.test(last || '') || first > last ||
      !symbols.length || symbols.length > 40 || symbols.some(s => !/^[A-Z]+$/.test(s))) {
    throw new Error('Invalid pilot arguments');
  }
  const sessionPath = path.resolve(dashboard, 'cloud-session.js');
  if (!existsSync(sessionPath)) throw new Error('Dashboard cloud-session.js not found');
  const { credential, reader } = require(sessionPath);
  if (!existsSync(credential)) throw new Error('Cloud session not configured; use Connect-Cloud-Session.cmd');
  const started = performance.now();
  const result = await collect(createRequester(reader(fetch)), symbols, first, last, line => console.error(line));
  result.seconds = (performance.now() - started) / 1000;
  process.stdout.write(JSON.stringify(result));
}

if (require.main === module) main().catch(error => {
  const messages = ['Invalid pilot arguments', 'Dashboard cloud-session.js not found',
    'Cloud session not configured; use Connect-Cloud-Session.cmd'];
  console.error(messages.includes(error.message) ? error.message : 'Questrade pilot setup failed');
  process.exitCode = 1;
});

module.exports = { createRequester, normalizeCandles, collect };
