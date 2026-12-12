/* Synthetic DOM/API tests: no real submission, browser, or market database. */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require('node:path').join(__dirname, '../ui_v2/components/backtest.js'), 'utf8');
const flush = () => new Promise(resolve => setImmediate(resolve));
function catalog() {
  return { strategies: { synthetic: { name: '合成动态策略', category: '动态分类', instant: true, defaults: { topn: 7, stocks: 350 } } },
    form: { defaults: { topn: 3, stocks: 200, start: '2020-01-01', end: '2022-01-01' },
      limits: { topn: { min: 1, max: 30, step: 1 }, stocks: { min: 50, max: 600, step: 50 } } },
    runtime: { poll_interval_seconds: 2, request_timeout_ms: 900 } };
}
function harness(api, storage = new Map()) {
  const fields = {};
  for (const name of ['category', 'search', 'strategy', 'topn', 'stocks', 'start', 'end', 'run', 'recover', 'description', 'status', 'result']) {
    fields[name] = { value: '', disabled: false, hidden: false, textContent: '', setAttribute(key, value) { this[key] = value; },
      set innerHTML(html) { this.html = html; const match = html.match(/<option value="([^"]*)"/); if (match) this.value = match[1]; },
      get innerHTML() { return this.html || ''; } };
  }
  const host = { innerHTML: '', querySelector(selector) { return fields[selector.match(/data-field="([^"]+)"/)[1]]; } };
  const window = { LW: { api }, crypto: { randomUUID: () => 'synthetic-request-id' } };
  const timers = [];
  const context = { window, document: { getElementById: () => host },
    localStorage: { getItem: k => storage.get(k) || null, setItem: (k, v) => storage.set(k, v), removeItem: k => storage.delete(k) },
    setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; }, clearTimeout() {} };
  vm.runInNewContext(source, context);
  window.LW.backtest.mount(host);
  return { fields, storage, timers, component: window.LW.backtest };
}

test('both defaults and category choices come from the server catalog', async () => {
  const h = harness({ get: async () => catalog() });
  await flush();
  assert.equal(h.fields.topn.value, 7);
  assert.equal(h.fields.stocks.value, 350);
  assert.equal(h.fields.start.value, '2020-01-01');
  assert.match(h.fields.category.innerHTML, /动态分类/);
  assert.equal(h.fields.run.disabled, false);
});

test('missing catalog disables execution without an embedded strategy fallback', async () => {
  const h = harness({ get: async () => { throw new Error('offline'); } });
  await flush();
  assert.equal(h.fields.run.disabled, true);
  assert.match(h.fields.description.textContent, /策略目录不可用/);
  assert.doesNotMatch(h.fields.strategy.innerHTML, /tech3|script1/);
});

test('a lost submit response is never resubmitted; status queries retain the same ID', async () => {
  let posts = 0;
  const gets = [];
  const h = harness({
    get: async (url, opts) => {
      gets.push({ url, opts });
      return url.includes('strategies') ? catalog() : { job: { request_id: 'synthetic-request-id', state: 'running', timeout_seconds: 60 } };
    },
    post: async () => { posts++; throw new Error('timeout'); }
  });
  await flush();
  h.fields.run.onclick(); h.fields.run.onclick();
  await flush();
  assert.equal(posts, 1);
  assert.equal(h.fields.run.disabled, true);
  assert.equal(h.fields.recover.hidden, false);
  assert.match(h.fields.status.textContent, /提交结果待确认/);
  await h.fields.recover.onclick();
  assert.equal(posts, 1);
  assert.match(gets.at(-1).url, /request_id=synthetic-request-id/);
  assert.equal(gets.at(-1).opts.allowStale, false);
  assert.equal(gets.at(-1).opts.bypass, true);
  assert.equal(gets.at(-1).opts.retry, 0);
});

test('reload recovers an already submitted job with GET and clears the saved ID on completion', async () => {
  const storage = new Map([['quant.backtest.pending', JSON.stringify({ request_id: 'recovered-request' })]]);
  let posts = 0;
  const h = harness({ get: async url => url.includes('strategies') ? catalog() :
    { job: { request_id: 'recovered-request', state: 'succeeded', result: { metrics: {}, params: {}, nav: [] } } },
    post: async () => { posts++; } }, storage);
  await flush(); await flush();
  assert.equal(posts, 0);
  assert.equal(storage.has('quant.backtest.pending'), false);
  assert.equal(h.fields.run.disabled, false);
  assert.match(h.fields.status.textContent, /回测已完成/);
});

test('result labels escape input and missing metrics do not become zero', async () => {
  const h = harness({ get: async () => catalog() });
  await flush();
  const html = h.component.renderResult({ metrics: {}, params: { name: '<script>' }, nav: [] });
  assert.match(html, /&lt;script&gt;/);
  assert.doesNotMatch(html, /0\.00%/);
});
