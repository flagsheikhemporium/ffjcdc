/* Pure transport regressions. No live APIs, approvals, or database writes. */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../ui_v2/core/api.js'), 'utf8');
function harness(fetcher) {
  const events = [];
  const window = { dispatchEvent: e => events.push(e.detail), CustomEvent: class {
    constructor(type, opts) { this.type = type; this.detail = opts.detail; }
  }};
  const context = { window, fetch: fetcher, AbortController, setTimeout, clearTimeout,
    document: { hidden: false } };
  vm.createContext(context);
  vm.runInContext(source, context);
  return { api: window.LW.api, context, events };
}
function response(data, status = 200) {
  return { ok: status >= 200 && status < 300, status, json: () => Promise.resolve(data) };
}

test('timeout aborts a stalled request and clears its in-flight entry', async () => {
  let signal;
  const h = harness((_, opts) => { signal = opts.signal; return new Promise(() => {}); });
  await assert.rejects(h.api.get('/slow', { timeout: 5, retry: 0 }), { name: 'TimeoutError' });
  assert.equal(signal.aborted, true);
  h.context.fetch = () => Promise.resolve(response({ value: 'new' }));
  assert.equal((await h.api.get('/slow')).value, 'new');
});

test('timeout includes a stalled response body', async () => {
  const h = harness(() => Promise.resolve({ ok: true, status: 200, json: () => new Promise(() => {}) }));
  await assert.rejects(h.api.get('/body', { timeout: 5, retry: 0 }), { name: 'TimeoutError' });
});

test('retry is bounded, succeeds, and then shares cached data', async () => {
  let calls = 0;
  const h = harness(() => ++calls < 3 ? Promise.reject(new Error('offline')) : Promise.resolve(response({ n: 3 })));
  assert.equal((await h.api.get('/retry', { retry: 2 })).n, 3);
  assert.equal((await h.api.get('/retry')).n, 3);
  assert.equal(calls, 3);
});

test('both attempts fail before stale fallback; metadata and event mark the old data', async () => {
  const h = harness(() => Promise.resolve(response({ n: 1 })));
  const original = await h.api.get('/stale');
  let calls = 0;
  h.context.fetch = () => { calls++; return Promise.reject(new Error('offline')); };
  const stale = await h.api.get('/stale', { bypass: true });
  assert.equal(calls, 2);
  assert.equal(stale, original);
  assert.equal(stale._api.stale, true);
  assert.equal(h.api.metadata('/stale').error, 'offline');
  assert.equal(h.events.at(-1).stale, true);
  assert.equal(JSON.stringify(stale), '{"n":1}');
  await assert.rejects(h.api.get('/stale', { bypass: true, allowStale: false, retry: 0 }), /offline/);
  assert.equal(h.api.metadata('/stale').stale, true);
});

test('4xx error is not retried and preserves the server explanation', async () => {
  let calls = 0;
  const h = harness(() => { calls++; return Promise.resolve(response({ ok: false, error: '门控阻断' }, 403)); });
  await assert.rejects(h.api.get('/blocked'), e => e.status === 403 && e.message === '门控阻断' && e.response.ok === false);
  assert.equal(calls, 1);
});

test('POST writes are never retried and include timeout plus response details', async () => {
  let calls = 0;
  const h = harness(() => { calls++; return Promise.resolve(response({ error: '当前禁止买入' }, 403)); });
  await assert.rejects(h.api.post('/write', {}), e => e.message === '当前禁止买入' && e.status === 403);
  assert.equal(calls, 1);
  h.context.fetch = () => { calls++; return new Promise(() => {}); };
  await assert.rejects(h.api.post('/write', {}, { timeout: 5 }), { name: 'TimeoutError' });
  assert.equal(calls, 2);
});

test('clearing cache during an old request prevents it overwriting newer data', async () => {
  let resolveOld;
  const h = harness(() => new Promise(resolve => { resolveOld = resolve; }));
  const old = h.api.get('/clear', { timeout: 100 });
  await Promise.resolve();
  h.api.clear();
  h.context.fetch = () => Promise.resolve(response({ value: 'fresh' }));
  await h.api.get('/clear');
  resolveOld(response({ value: 'old' }));
  await old;
  assert.equal((await h.api.get('/clear')).value, 'fresh');
});

test('array responses retain their shape and metadata is non-enumerable', async () => {
  const h = harness(() => Promise.resolve(response([{ code: 'demo' }])));
  const data = await h.api.get('/array');
  assert.equal(Array.isArray(data), true);
  assert.equal(data._api.stale, false);
  assert.equal(JSON.stringify(data), '[{"code":"demo"}]');
});

test('a 200 business failure is never cached as successful data', async () => {
  let calls = 0;
  const h = harness(() => { calls++; return Promise.resolve(response({ ok: false, error: '缺少数据' })); });
  await assert.rejects(h.api.get('/business'), /缺少数据/);
  await assert.rejects(h.api.get('/business'), /缺少数据/);
  assert.equal(calls, 2);
});

test('stale cache has a visible notice that clears after a successful refresh', async () => {
  const h = harness(() => Promise.resolve(response({ n: 1 })));
  let banner;
  h.context.document = {
    body: { insertBefore: element => { banner = element; }, firstChild: null },
    querySelector: () => null,
    getElementById: () => banner,
    createElement: () => ({ style: {}, setAttribute() {} })
  };
  await h.api.get('/visible');
  h.context.fetch = () => Promise.reject(new Error('offline'));
  await h.api.get('/visible', { bypass: true, retry: 0 });
  assert.match(banner.textContent, /当前显示缓存数据/);
  assert.equal(banner.hidden, false);
  h.context.fetch = () => Promise.resolve(response({ n: 2 }));
  await h.api.get('/visible', { bypass: true });
  assert.equal(banner.hidden, true);
});

test('server partial or stale evidence is surfaced even after an HTTP 200', async () => {
  const h = harness(() => Promise.resolve(response({ ok: true, rows: [],
    _meta: { available: true, status: 'partial', stale: false } })));
  const data = await h.api.get('/partial');
  assert.equal(data._api.stale, true);
  assert.equal(h.api.metadata('/partial').serverStatus, 'partial');
  await assert.rejects(h.api.get('/partial', { bypass: true, allowStale: false }), /数据来源未就绪/);
});

test('bypass starts a fresh request and older completion cannot overwrite it', async () => {
  let resolveOld;
  const h = harness(() => new Promise(resolve => { resolveOld = resolve; }));
  const old = h.api.get('/bypass', { timeout: 100 });
  await Promise.resolve();
  h.context.fetch = () => Promise.resolve(response({ value: 'fresh' }));
  assert.equal((await h.api.get('/bypass', { bypass: true })).value, 'fresh');
  resolveOld(response({ value: 'old' }));
  await old;
  assert.equal((await h.api.get('/bypass')).value, 'fresh');
});

test('strict consumers never inherit stale fallback from a shared request', async () => {
  const h = harness(() => Promise.resolve(response({ n: 1 })));
  await h.api.get('/shared');
  h.context.fetch = () => Promise.reject(new Error('offline'));
  await h.api.get('/shared', { bypass: true, retry: 0 });
  let rejectRefresh;
  h.context.fetch = () => new Promise((_, reject) => { rejectRefresh = reject; });
  const tolerant = h.api.get('/shared', { retry: 0 });
  await Promise.resolve();
  const strict = h.api.get('/shared', { allowStale: false });
  rejectRefresh(new Error('offline'));
  assert.equal((await tolerant)._api.stale, true);
  await assert.rejects(strict, /offline/);
});

test('a strict first read rejects partial evidence and retains the source warning', async () => {
  const h = harness(() => Promise.resolve(response({ ok: true, rows: [],
    _meta: { available: false, status: 'unavailable' } })));
  await assert.rejects(h.api.get('/unknown', { allowStale: false }), /数据来源未就绪/);
  assert.equal(h.api.metadata('/unknown').stale, true);
  assert.equal(h.api.metadata('/unknown').cached, false);
});

test('a first unavailable request shows a notice without inventing a snapshot date', async () => {
  const h = harness(() => Promise.reject(new Error('offline')));
  let banner;
  h.context.document = {
    body: { insertBefore: element => { banner = element; }, firstChild: null },
    querySelector: () => null, getElementById: () => banner,
    createElement: () => ({ style: {}, setAttribute() {} })
  };
  await assert.rejects(h.api.get('/cold', { retry: 0 }), /offline/);
  assert.equal(h.api.metadata('/cold').unavailable, true);
  assert.equal(banner.hidden, false);
  assert.match(banner.textContent, /尚未取得可用快照/);
  assert.doesNotMatch(banner.textContent, /1970/);
  h.context.fetch = () => Promise.resolve(response({ n: 1 }));
  await h.api.get('/cold', { bypass: true });
  assert.equal(banner.hidden, true);
});
