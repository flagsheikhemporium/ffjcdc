// 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
/* Shared catalog-driven backtest form. POST once; GET only observes that run.
 * A lost POST response keeps its request_id and offers status recovery, never
 * a second automatic submission. Both backtest entry points mount this module.
 */
(function (win) {
  'use strict';
  var STORAGE = 'quant.backtest.pending';
  function esc(v) { return String(v == null ? '' : v).replace(/[&<>"']/g, function (c) {
    return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
  }); }
  function pct(v) { return typeof v === 'number' && isFinite(v) ? (v * 100).toFixed(2) + '%' : '—'; }
  function fixed(v) { return typeof v === 'number' && isFinite(v) ? v.toFixed(2) : '—'; }
  function persist(pending) { try {
    if (pending) localStorage.setItem(STORAGE, JSON.stringify(pending)); else localStorage.removeItem(STORAGE);
  } catch (_) {} }
  function restored() { try { return JSON.parse(localStorage.getItem(STORAGE)); } catch (_) { return null; } }
  function requestId() {
    return win.crypto && win.crypto.randomUUID ? win.crypto.randomUUID() :
      Date.now().toString(36) + '_' + Math.random().toString(36).slice(2) + Math.random().toString(36).slice(2);
  }
  function chart(d) {
    var nav = d.nav || [], bench = d.bench_nav || [], dates = d.dates || [];
    var all = nav.concat(bench).filter(function (v) { return typeof v === 'number' && isFinite(v); });
    if (!all.length) return '<div class="mini">无净值数据</div>';
    var lo = Math.min.apply(null, all), hi = Math.max.apply(null, all);
    if (hi === lo) hi = lo + 1;
    function line(values, color, dash) {
      var pts = values.map(function (v, i) { return (40 + i * 820 / Math.max(1, values.length - 1)).toFixed(1) + ',' +
        (12 + 210 * (1 - (v - lo) / (hi - lo))).toFixed(1); }).join(' ');
      return '<polyline points="' + pts + '" fill="none" stroke="' + color + '" stroke-width="2"' + (dash ? ' stroke-dasharray="5,4"' : '') + '/>';
    }
    return '<svg viewBox="0 0 900 250" role="img" aria-label="策略与基准净值曲线" style="width:100%;height:auto">' +
      line(bench, '#f2c94c', true) + line(nav, '#5e6ad2') +
      '<text x="40" y="245" fill="currentColor" font-size="11">' + esc(dates[0]) + '</text>' +
      '<text x="860" y="245" text-anchor="end" fill="currentColor" font-size="11">' + esc(dates[dates.length - 1]) + '</text></svg>';
  }
  function renderResult(d) {
    var m = d.metrics || {}, params = d.params || {}, acceptance = d.acceptance || params.acceptance || {};
    var metrics = [['年化收益', pct(m.annual_return)], ['最大回撤', pct(m.max_drawdown)],
      ['夏普', fixed(m.sharpe)], ['索提诺', fixed(m.sortino)], ['卡玛', fixed(m.calmar)],
      ['期末净值', fixed(m.final_nav)], ['日胜率', pct(m.win_rate)], ['月胜率', pct(m.monthly_win_rate)]];
    return '<div style="display:flex;flex-wrap:wrap;gap:18px;margin:14px 0">' + metrics.map(function (item) {
      return '<div class="mini">' + item[0] + '<br><b style="font-size:20px">' + item[1] + '</b></div>';
    }).join('') + '</div>' + chart(d) +
      '<div class="mini">蓝=策略净值 · 金虚线=全池等权基准 · ' + esc(params.name || params.strategy) +
      ' · ' + esc(params.actual_start || params.start) + ' ~ ' + esc(params.actual_end || params.end) + '</div>' +
      '<div class="mini" style="margin-top:8px">验收：' + esc(acceptance.verdict || d.verdict || '以归档验收证据为准') +
      ' · 成交、成本、覆盖和近似限制见归档。回测仅供研究。</div>';
  }
  function mount(host, opts) {
    opts = opts || {};
    if (typeof host === 'string') host = document.getElementById(host);
    if (!host) return;
    host.innerHTML = '<div class="bt-ctl" style="display:flex;flex-wrap:wrap;gap:12px;align-items:end">' +
      '<label>筛选 <select data-field="category"><option value="">全部</option></select></label>' +
      '<input data-field="search" placeholder="搜索策略…">' +
      '<label>策略 <select data-field="strategy" disabled><option>加载目录…</option></select></label>' +
      '<label>TopN <input data-field="topn" type="number" style="width:64px"></label>' +
      '<label>股票数 <input data-field="stocks" type="number" style="width:76px"></label>' +
      '<label>起 <input data-field="start" type="date"></label><label>止 <input data-field="end" type="date"></label>' +
      '<button class="v2-btn" data-field="run" disabled>运行回测</button>' +
      '<button class="v2-btn" data-field="recover" hidden>查询原请求状态</button></div>' +
      '<div class="mini" data-field="description" style="margin:10px 0">加载策略目录…</div>' +
      '<div class="mini" data-field="status" role="status"></div><div data-field="result"></div>';
    function el(name) { return host.querySelector('[data-field="' + name + '"]'); }
    var cfg = null, strategies = {}, pending = restored(), timer, disposed = false;
    function lock() { el('run').disabled = !cfg || !!pending || !strategies[el('strategy').value] || strategies[el('strategy').value].instant === false; }
    function message(value) { el('status').textContent = value; }
    function apply() {
      var strategy = strategies[el('strategy').value];
      if (strategy && cfg) {
        var defaults = Object.assign({}, cfg.form.defaults, strategy.defaults || {});
        ['topn', 'stocks', 'start', 'end'].forEach(function (name) { el(name).value = defaults[name] == null ? '' : defaults[name]; });
        el('description').textContent = (strategy.desc || strategy.name || '') + (strategy.instant === false ? '（此策略需要批处理入口）' : '');
      } else el('description').textContent = '无可用策略';
      lock();
    }
    function options() {
      var selected = el('strategy').value, category = el('category').value, query = el('search').value.trim().toLowerCase();
      var ids = Object.keys(strategies).filter(function (id) {
        var s = strategies[id];
        return (!category || s.category === category) && (!query || (s.name + ' ' + (s.desc || '') + ' ' + (s.factors || []).join(' ')).toLowerCase().indexOf(query) >= 0);
      });
      el('strategy').innerHTML = ids.map(function (id) { return '<option value="' + esc(id) + '">' + esc(strategies[id].name || id) + '</option>'; }).join('') || '<option value="">无匹配策略</option>';
      if (ids.indexOf(selected) >= 0) el('strategy').value = selected;
      apply();
    }
    function observe() {
      if (!pending || disposed) return Promise.resolve();
      clearTimeout(timer);
      el('recover').hidden = true;
      return win.LW.api.get('/api/backtests/status?request_id=' + encodeURIComponent(pending.request_id),
        { bypass: true, allowStale: false, retry: 0, timeout: cfg ? cfg.runtime.request_timeout_ms : undefined }).then(function (data) {
        if (disposed) return;
        var job = data.job;
        if (!job || job.request_id !== pending.request_id) throw new Error('任务状态与原请求不匹配');
        if (job.state === 'queued' || job.state === 'running') {
          message((job.state === 'queued' ? '已受理，等待启动' : '回测运行中') + ' · 请求 ' + job.request_id + ' · 时限 ' + job.timeout_seconds + ' 秒');
          if (cfg) timer = setTimeout(observe, cfg.runtime.poll_interval_seconds * 1000);
          else el('recover').hidden = false;
          return;
        }
        if (job.state === 'succeeded') {
          el('result').innerHTML = renderResult(job.result || {});
          message('回测已完成 · 请求 ' + job.request_id);
          if (opts.onComplete) opts.onComplete(job);
        } else message('任务结束：' + (job.error || job.state) + ' · 请求 ' + job.request_id);
        pending = null; persist(null); lock();
      }).catch(function (err) {
        if (disposed) return;
        message('原请求状态待确认：' + err.message + '。请查询原请求；不会重复提交。');
        el('recover').hidden = false;
      });
    }
    el('run').onclick = function () {
      if (pending || !cfg || el('run').disabled) return;
      var params = { request_id: requestId(), strategy: el('strategy').value };
      ['topn', 'stocks', 'start', 'end'].forEach(function (name) { params[name] = el(name).value; });
      pending = params; persist(pending); lock();
      el('result').innerHTML = ''; message('正在提交回测请求…');
      win.LW.api.post('/api/backtests/runs', params, { timeout: cfg.runtime.request_timeout_ms }).then(function () {
        return observe();
      }).catch(function (err) {
        if ([400, 409, 429].indexOf(err.status) >= 0) {
          pending = null; persist(null); lock(); message('请求未受理：' + err.message);
        } else {
          message('提交结果待确认：' + err.message + '。请查询原请求；不会重复提交。');
          el('recover').hidden = false;
        }
      });
    };
    el('recover').onclick = observe;
    el('strategy').onchange = apply;
    el('category').onchange = options;
    el('search').oninput = options;
    win.LW.api.get('/api/live/backtest_strategies', { bypass: true, allowStale: false }).then(function (data) {
      cfg = data; strategies = data.strategies || {};
      if (!cfg.form || !cfg.runtime) throw new Error('目录缺少表单或任务设置');
      ['topn', 'stocks'].forEach(function (name) {
        ['min', 'max', 'step'].forEach(function (key) { el(name).setAttribute(key, cfg.form.limits[name][key]); });
      });
      var categories = Array.from(new Set(Object.keys(strategies).map(function (id) { return strategies[id].category; }).filter(Boolean)));
      el('category').innerHTML = '<option value="">全部</option>' + categories.map(function (c) { return '<option value="' + esc(c) + '">' + esc(c) + '</option>'; }).join('');
      el('strategy').disabled = false; options();
      if (pending) observe();
    }).catch(function (err) {
      cfg = null; el('strategy').disabled = true; lock();
      el('description').textContent = '策略目录不可用：' + err.message;
      if (pending) { message('有待确认的回测请求，请查询原请求状态'); el('recover').hidden = false; }
    });
    return function () { disposed = true; clearTimeout(timer); };
  }
  win.LW = win.LW || {};
  win.LW.backtest = { mount: mount, renderResult: renderResult };
})(window);
