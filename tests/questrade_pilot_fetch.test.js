'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { createRequester, normalizeCandles, collect } = require('../scripts/questrade_pilot_fetch');

test('normalizes Eastern dates, deduplicates and reports malformed input', () => {
  const valid = { start: '2026-12-17T00:00:00-05:00', open: 10, high: 12, low: 9, close: 11, volume: 200 };
  const result = normalizeCandles([valid, { ...valid, close: 10 },
    { ...valid, start: '2026-12-18T00:00:00Z', volume: null },
    { ...valid, start: '2026-12-16T00:00:00-05:00', close: 0 },
    { ...valid, start: '2026-12-19T00:00:00-05:00' }], '2026-12-16', '2026-12-17');
  assert.equal(result.rows.length, 1);
  assert.equal(result.rows[0].date, '2026-12-17');
  assert.equal(result.duplicates, 2);
  assert.equal(result.badClose, 1);
  assert.equal(result.badVolume, 1);
});

test('401 rereads session once; attempts are paced and counted', async () => {
  let loads = 0, invalidations = 0;
  const load = async () => { loads++; return { api_server: 'https://api.example.questrade.com',
    expires_at: Date.now()+60000, access_token: 'mock' }; };
  load.invalidate = () => { invalidations++; };
  const delays = [];
  let calls = 0;
  const request = async () => {
    calls++;
    return calls === 1 ? { status: 401, ok: false } : { status: 200, ok: true, json: async () => ({ ok: true }) };
  };
  const qt = createRequester(load, request, async ms => delays.push(ms));
  assert.deepEqual(await qt.get('symbols?names=SPY', 'lookup'), { ok: true });
  assert.equal(qt.count(), 2);
  assert.equal(loads, 2);
  assert.equal(invalidations, 1);
  assert.deepEqual(delays, [1000, 1000]);
});

test('rate limit aborts collection before launching remaining candles', async () => {
  const routes = [];
  const qt = { count: () => routes.length, get: async (route, stage) => {
    routes.push(route);
    if (route.startsWith('symbols')) return { symbols: [{ symbol: 'SPY', symbolId: 1 }, { symbol: 'AAA', symbolId: 2 }] };
    throw Object.assign(new Error('mock'), { status: 429, stage });
  } };
  const result = await collect(qt, ['SPY', 'AAA'], '2025-01-01', '2025-12-31');
  assert.equal(routes.length, 2);
  assert.equal(result.fatal, 'SPY candles: HTTP 429');
  assert.equal(result.requests, 2);
});
