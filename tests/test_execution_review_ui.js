// 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

function render(data) {
  const nodes = [];
  const createElement = tag => {
    const element = { tag, style: {}, children: [], textContent: '',
      appendChild(child) { this.children.push(child); },
      replaceChildren() { this.children = []; } };
    Object.defineProperty(element, 'innerHTML', { set() { throw Error('HTML interpolation prohibited'); } });
    nodes.push(element);
    return element;
  };
  const context = { window: { LW: {} }, document: { createElement } };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../ui_v2/core/execution_review.js'), 'utf8'), context);
  const target = createElement('div');
  context.window.LW.executionReview(target, data);
  return nodes;
}

test('execution returns are already pct; unavailable comparisons are withheld; text stays literal', () => {
  const nodes = render({ available: true, scope_note: '<img src=x onerror=alert(1)>',
    max_exit_retry_sessions: 7, exit_policy: '最多追加max_exit_retry_sessions次',
    cost_model: {commission_per_side: 0.00026, slippage_per_side: 0.001,
      stamp_duty_schedule: [{start:'2023-08-28', rate:0.0005}]},
    rows: [{ otype: '<b>type</b>', horizon_sessions: 5, n_completed: 2, n_rejected: 1, n_pending: 0,
      actual_net_mean_pct: -1.25, paired_market_mean_pct: 4.5, excess_mean_pct: -5.75, comparable: false }],
    historical_rows: [{ horizon_sessions: 5, n_decisions: 3, n_completed: 3, n_rejected: 0, n_pending: 0, net_mean_pct: 2.5 }] });
  const texts = nodes.map(node => node.textContent);
  assert.ok(texts.includes('-1.25%'));
  assert.ok(texts.includes('2.50%'));
  assert.ok(!texts.includes('4.50%'));
  assert.ok(texts.includes('<b>type</b>'));
  assert.ok(texts.includes('<img src=x onerror=alert(1)>'));
  assert.ok(texts.includes('单边佣金 0.026% · 单边滑点 0.1%'));
  assert.ok(texts.includes('卖出印花税 0.05% · 2023-08-28 起'));
  assert.ok(texts.includes('最多追加7次'));
  assert.ok(texts.every(text => !text.includes('max_exit_retry_sessions')));
});

test('stale/incomplete artifacts never render result tables', () => {
  const nodes = render({ available: false, status: 'stale', rows: [{actual_net_mean_pct: 99}], progress: {done: 1, total: 4} });
  assert.equal(nodes.filter(node => node.tag === 'table').length, 0);
  assert.ok(nodes.some(node => node.textContent === '已处理 1 / 4'));
});
