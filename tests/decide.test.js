// 📡 Signals → https://194-242-56-10.sslip.io/m/gh
const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

function client(context, decisions = []) {
  const requests = [], posts = [], toast = { style: {} };
  const document = { getElementById: () => toast, querySelectorAll: () => [] };
  const window = { confirm: () => true, crypto: { randomUUID: () => 'request-id' } };
  window.LW = { api: {
    get: async (url, options) => {
      requests.push({ url, options });
      if (url === '/api/decision_context') return context;
      if (url === '/api/decisions') return decisions;
      return {};
    },
    post: async (url, body) => { posts.push({ url, body }); return { ok: true }; },
    clear() {},
  } };
  const sandbox = { window, document, LW: window.LW, setTimeout: () => 1, clearTimeout() {}, Promise };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../ui_v2/components/decide.js'), 'utf8'), sandbox);
  return { decide: window.LW.decide, requests, posts };
}

const allowed = { allow_buy: true, by_code: { 'TEST.SH': { allow_buy: true } }, candidates: [{ code: 'TEST.SH', status: '待审批' }] };

test('backend denial cannot be bypassed by a confirmation dialog', async () => {
  const c = client({ allow_buy: false, reason: '不适合买入', timing: { level: '不适合买入' } });
  const result = await c.decide.approve('TEST.SH', 'buy');
  assert.equal(result.ok, false);
  assert.equal(c.posts.length, 0);
  const options = c.requests.find(r => r.url === '/api/decision_context').options;
  assert.equal(options.allowStale, false);
  assert.equal(options.bypass, true);
});

test('double click shares one approval and carries a request id', async () => {
  const c = client(allowed);
  await Promise.all([c.decide.approve('TEST.SH', 'buy'), c.decide.approve('TEST.SH', 'buy')]);
  assert.equal(c.posts.length, 1);
  assert.equal(c.posts[0].body.request_id, 'request-id');
});

test('persisted approval is loaded before a buy is submitted', async () => {
  const context = { ...allowed, candidates: [{ code: 'TEST.SH', status: '已买入' }] };
  const c = client(context, [{ code: 'TEST.SH', action: 'buy' }]);
  const result = await c.decide.approve('TEST.SH', 'buy');
  assert.equal(result.skipped, true);
  assert.equal(c.posts.length, 0);
});

test('a recorded undo restores pending status', async () => {
  const c = client(allowed, [{ code: 'TEST.SH', action: 'buy' }, { code: 'TEST.SH', action: 'undo' }]);
  const result = await c.decide.approve('TEST.SH', 'buy');
  assert.equal(result.ok, true);
  assert.equal(c.posts.length, 1);
});
