/* Isolated frontend regressions: synthetic messages/data only, no live APIs. */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const read = name => fs.readFileSync(path.join(__dirname, '..', name), 'utf8');
function load(file, extras = {}) {
  const window = { matchMedia: () => ({ matches: true }), LW: {}, ...extras.window };
  const context = { window, setTimeout, clearTimeout, Promise, ...extras };
  context.window = window;
  vm.runInNewContext(read(file), context);
  return { window, context };
}
const flush = async () => { for (let i = 0; i < 15; i++) await Promise.resolve(); };

test('numeric animation preserves one sign in reduced and animated paths', () => {
  for (const reduced of [true, false]) {
    const { window } = load('ui_v2/core/render.js');
    window.matchMedia = () => ({ matches: reduced });
    let time = 0;
    window.requestAnimationFrame = callback => { callback(time); time += 2000; };
    // Advance time before entering a recursively scheduled frame.
    window.requestAnimationFrame = callback => { const current = time; time += 2000; callback(current); };
    for (const [input, expected] of [['-5.67%', '-5.67 %'], ['+5.67%', '+5.67 %'], ['0%', '0 %'], ['1,234 只', '1234 只']]) {
      const element = {}; time = 0;
      window.LW.render.countUp(element, input);
      assert.equal(element.textContent, expected);
    }
  }
});

test('escaping covers HTML and attributes without changing the value formatter or SVG markup', () => {
  const { window } = load('ui_v2/core/render.js');
  const R = window.LW.render;
  const attack = `<img src=x onerror="alert('x')">&`;
  assert.equal(R._f(attack), attack);
  assert.equal(R._f(0), 0);
  assert.equal(R.text(attack), '&lt;img src=x onerror=&quot;alert(&#39;x&#39;)&quot;&gt;&amp;');
  assert.equal(R.escapeAttr('" onmouseover="x'), '&quot; onmouseover=&quot;x');
  assert.match(R.spark([1, 2, 3], '" onload="attack'), /^<svg/);
  assert.doesNotMatch(R.spark([1, 2, 3], '" onload="attack'), /onload/);
});

test('research labels follow API configuration and actual timing weights', async () => {
  const { window } = load('ui_v2/core/render.js');
  window.LW.api = { get: async () => ({ research_display: { factor_rating: {
    strong_above: 70, weak_below: 30, chip_above: 60, labels: { strong: 'configured strong', neutral: 'middle', weak: 'weak' }
  }}}) };
  await window.LW.render.loadEnums();
  assert.equal(window.LW.render.factorRating(60).label, 'middle');
  assert.equal(window.LW.render.factorRating(71).label, 'configured strong');
  assert.equal(window.LW.render.factorChipClass(61), 'b-good');
  assert.equal(window.LW.render.timingDescription({ weights: { A: .3, B: .7 }, dimensions_order: ['B', 'A'] }), 'B70% · A30%');
  assert.equal(window.LW.render.timingDescription({}), '实际权重待核验');
});

test('send freezes persona/snapshot, waits for its new user/reply, and records once', async () => {
  const { window } = load('ui_v2/core/chat_flow.js');
  const target = { kind: 'niu', persona: 'persona-A' };
  const old = [{ id: 'old-user', role: 'user', text: 'same question' }, { id: 'old-agent', role: 'assistant', text: 'old reply' }];
  const fresh = old.concat([{ id: 'new-user', role: 'user', text: 'same question' }, { id: 'new-agent', role: 'assistant', text: 'new reply' }]);
  const posts = [], queries = [];
  let reads = 0, running = 0, maximum = 0, clock = 0;
  await window.LW.chatFlow.send({ target, snapshot: 'snapshot A', snapshotDate: '2026-01-01', text: 'same question',
    now: () => clock, sleep: async () => { clock += 3000; target.persona = 'persona-B'; },
    get: async url => { queries.push(url); running++; maximum = Math.max(maximum, running); await flush(); running--; return { messages: ++reads < 3 ? old : fresh }; },
    post: async (url, body) => { posts.push({ url, body }); return url.includes('/record') ? { recorded: 1 } : { ok: true, accepted: true }; },
    status() {}, messages() {}
  });
  assert.equal(maximum, 1);
  assert.equal(posts.length, 2);
  assert.ok(queries.every(url => url.includes('persona-A')));
  assert.equal(posts[1].body.persona, 'persona-A');
  assert.equal(posts[1].body.snapshot_date, '2026-01-01');
  assert.equal(posts[1].body.message_id, 'new-agent');
  assert.equal(posts[1].body.text, 'new reply');
});

test('historical assistant replies never complete a new send or create a record', async () => {
  const { window } = load('ui_v2/core/chat_flow.js');
  let clock = 0, posts = 0;
  await assert.rejects(window.LW.chatFlow.send({ target: { kind: 'niu', persona: 'A' }, text: 'new question',
    waitMs: 5000, now: () => clock, sleep: async () => { clock += 3000; },
    get: async () => ({ messages: [{ id: 1, role: 'user', text: 'old question' }, { id: 2, role: 'assistant', text: 'old answer' }] }),
    post: async () => { posts++; return { ok: true, accepted: true }; }, status() {}, messages() {}
  }), /超时/);
  assert.equal(posts, 1);
});

test('lost export acknowledgement recovers the same request without another POST', async () => {
  const { window } = load('ui_v2/core/export_job.js');
  let posts = 0, reads = 0;
  const options = { requestId: 'synthetic-id', format: 'html', interval: 1, timeout: 50, sleep: async () => {}, update() {}, api: {
    post: async () => { posts++; throw new Error('timeout'); },
    get: async url => { reads++; assert.match(url, /request_id=synthetic-id/); return { job: { state: reads > 1 ? 'succeeded' : 'running', result: { filename: 'safe.html' } } }; }
  }};
  const result = await window.LW.exportJob.run(options);
  assert.equal(result.state, 'succeeded');
  assert.equal(posts, 1);
  await window.LW.exportJob.run({ ...options, resume: true });
  assert.equal(posts, 1);
});

test('explicit export rejection can be retried while conflict recovers the existing task', async () => {
  const { window } = load('ui_v2/core/export_job.js');
  for (const status of [400, 429]) {
    let reads = 0;
    await assert.rejects(window.LW.exportJob.run({ requestId: 'rejected', format: 'html', interval: 10, update() {}, api: {
      post: async () => { throw Object.assign(new Error('rejected'), { status }); },
      get: async () => { reads++; }
    }}), error => error.submissionRejected === true && (status !== 429 || error.retryAfterMs >= 1000));
    assert.equal(reads, 0);
  }
  let reads = 0;
  const result = await window.LW.exportJob.run({ requestId: 'existing', format: 'html', update() {}, api: {
    post: async () => { throw Object.assign(new Error('conflict'), { status: 409 }); },
    get: async () => { reads++; return { job: { state: 'succeeded' } }; }
  }});
  assert.equal(result.state, 'succeeded');
  assert.equal(reads, 1);
});

function sectorPage() {
  const elements = new Map(), timers = [];
  function element(id) {
    if (!elements.has(id)) elements.set(id, { id, style: {}, value: '', disabled: false, innerHTML: '', textContent: '', children: [], listeners: {}, classList: { toggle() {} },
      addEventListener(name, fn) { this.listeners[name] = fn; }, appendChild(child) { this.children.push(child); }, querySelectorAll() { return []; } });
    return elements.get(id);
  }
  const document = { getElementById: element, addEventListener() {}, createElement: () => ({}) };
  const { window } = load('ui_v2/core/render.js');
  window.LW.sidebar = { render() {} };
  window.LW.api = { get: async url => {
    if (url === '/api/live/enums') return {};
    if (url.endsWith('/sectors')) return { sectors: [{ code: 'A', name: '<unsafe>', n: 1 }] };
    throw new Error('synthetic offline');
  }};
  const script = [...read('ui_v2/pages/subj_quant.html').matchAll(/<script(?:\s[^>]*)?>([\s\S]*?)<\/script>/g)].map(x => x[1]).filter(Boolean).join('\n');
  vm.runInNewContext(script, { window, LW: window.LW, document, Promise, setTimeout: fn => { timers.push(fn); return timers.length; }, clearTimeout() {} });
  return { element, timers, window };
}

test('failed stock search settles visibly instead of leaving an unresolved promise', async () => {
  const h = sectorPage(); await flush();
  const input = h.element('stock-search'); input.value = 'synthetic';
  input.listeners.input.call(input); h.timers.shift()(); await flush();
  assert.match(h.element('stock-dropdown').textContent, /搜索失败/);
  assert.equal(h.element('stock-confirm').disabled, true);
});

test('failed stock diagnosis restores its selected-stock action', async () => {
  const h = sectorPage(); await flush();
  const get = h.window.LW.api.get;
  h.window.LW.api.get = async url => url.includes('/stock_search?') ? { stocks: [{ code: '000001', name: '<stock>' }] } : get(url);
  const dropdown = h.element('stock-dropdown');
  const pick = { getAttribute: key => key === 'data-key' ? '000001' : '<stock>' };
  dropdown.querySelectorAll = () => [pick];
  const input = h.element('stock-search'); input.value = 'synthetic';
  input.listeners.input.call(input); h.timers.shift()(); await flush();
  assert.match(dropdown.innerHTML, /&lt;stock&gt;/);
  pick.onclick();
  assert.equal(h.element('stock-confirm').disabled, false);
  h.element('stock-confirm').onclick(); await flush();
  assert.equal(h.element('stock-confirm').disabled, false);
  assert.match(h.element('stock-box').textContent, /诊断失败/);
});

test('sector selection escapes labels and failure clears all loading panels', async () => {
  const h = sectorPage(); await flush();
  const dropdown = h.element('sector-dropdown');
  const pick = { getAttribute: key => key === 'data-key' ? 'A' : '<unsafe>' };
  dropdown.querySelectorAll = () => [pick];
  h.element('sector-search').listeners.focus.call(h.element('sector-search'));
  assert.match(dropdown.innerHTML, /&lt;unsafe&gt;/);
  assert.doesNotMatch(dropdown.innerHTML, /<unsafe>/);
  pick.onclick(); h.element('sector-confirm').onclick(); await flush();
  for (const id of ['timing-box','factors-box','pitch-box','retail-box']) assert.match(h.element(id).textContent, /未完成/);
  assert.equal(h.element('sector-confirm').disabled, false);
});

test('holdings converts fractional returns and does not certify missing risk evidence', async () => {
  for (const risk of [[], [{ status: 'UNAVAILABLE' }], [{ status: 'PASS', assessment_complete: false }]]) {
    const elements = new Map();
    function element(id) {
      if (!elements.has(id)) elements.set(id, { innerHTML: '', textContent: '', style: {} });
      return elements.get(id);
    }
    const document = { getElementById: element, querySelectorAll: () => [] };
    const { window } = load('ui_v2/core/render.js');
    Object.assign(window.LW, { icons: {}, sidebar: { render() {} }, decide: { bind() {}, on() {} }, api: {
      get: async url => url.endsWith('/enums') ? {} : {
        portfolio: { positions: [] }, pnl: { total_ret: .1, total_value: 100, rows: [{ price_src: 'daily' }] },
        perf: { stats: { excess: .025 } }, position_risk: { positions: risk }
      }
    }});
    const script = [...read('ui_v2/pages/holdings.html').matchAll(/<script(?:\s[^>]*)?>([\s\S]*?)<\/script>/g)]
      .map(match => match[1]).filter(Boolean).join('\n');
    vm.runInNewContext(script, { window, LW: window.LW, document, setInterval() {} });
    await flush();
    const kpis = element('kpi-box').innerHTML;
    assert.match(kpis, /\+10\.00%/);
    assert.match(kpis, /2\.50%/);
    assert.match(kpis, /收盘价参考/);
    assert.doesNotMatch(kpis, /全部 PASS/);
    assert.match(kpis, /待核验|需核验/);
  }
});
