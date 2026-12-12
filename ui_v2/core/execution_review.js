// 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
(function (global) {
  'use strict';
  var LW = global.LW = global.LW || {};
  function node(tag, text) {
    var element = document.createElement(tag);
    if (text != null) element.textContent = String(text);
    return element;
  }
  function percent(value) {
    return typeof value === 'number' && Number.isFinite(value) ? value.toFixed(2) + '%' : '—';
  }
  function rate(value) {
    return typeof value === 'number' && Number.isFinite(value) ?
      (value * 100).toFixed(4).replace(/\.?0+$/, '') + '%' : '—';
  }
  function table(parent, headings, rows) {
    var wrap = node('div'); wrap.style.overflowX = 'auto';
    var grid = node('table'); grid.className = 'pt-table';
    var head = node('thead'), header = node('tr'), body = node('tbody');
    headings.forEach(function (label) { header.appendChild(node('th', label)); });
    head.appendChild(header); grid.appendChild(head);
    rows.forEach(function (values) {
      var row = node('tr');
      values.forEach(function (value) { row.appendChild(node('td', value)); });
      body.appendChild(row);
    });
    grid.appendChild(body); wrap.appendChild(grid); parent.appendChild(wrap);
  }
  LW.executionReview = function (element, review) {
    element.replaceChildren(); review = review || {};
    function note(text) {
      if (!text) return;
      var line = node('div', text); line.className = 'mini'; element.appendChild(line);
    }
    note(review.scope_note);
    if (!review.available) {
      note('成交回放尚未完成，或输入已更新，当前不提供收益比较。');
      if (review.progress) note('已处理 ' + review.progress.done + ' / ' + review.progress.total);
      return;
    }
    note(review.holding_definition);
    var retryCount = Number.isInteger(review.max_exit_retry_sessions) && review.max_exit_retry_sessions >= 0 ?
      String(review.max_exit_retry_sessions) : '待核验';
    note(String(review.exit_policy || '').replace(/\{?max_exit_retry_sessions\}?/g, retryCount));
    var costs = review.cost_model || {};
    note('单边佣金 ' + rate(costs.commission_per_side) + ' · 单边滑点 ' + rate(costs.slippage_per_side));
    (costs.stamp_duty_schedule || []).forEach(function (band) {
      note('卖出印花税 ' + rate(band.rate) +
        ' · ' + band.start + (band.end ? ' 至 ' + band.end : ' 起'));
    });
    note('数据截至 ' + (review.as_of || '未知') + ' · ' + (review.verdict || '待核验'));
    table(element, ['类型', '持有交易日', '已平仓 / 拒买 / 未完成或未核验', '已确认决策平均净收益', '同期市场净收益', '超额收益'],
      (review.rows || []).map(function (row) {
        var label = LW.render && LW.render.otypeCN ? LW.render.otypeCN(row.otype) : row.otype;
        return [label, row.horizon_sessions,
          row.n_completed + ' / ' + row.n_rejected + ' / ' + row.n_pending,
          percent(row.actual_net_mean_pct),
          row.comparable ? percent(row.paired_market_mean_pct) : '不可比',
          row.comparable ? percent(row.excess_mean_pct) : '不可比'];
      }));
    note('缓存市场历史参考');
    table(element, ['持有交易日', '决策数', '已平仓 / 拒买 / 未完成或未核验', '已确认决策平均净收益'],
      (review.historical_rows || []).map(function (row) {
        return [row.horizon_sessions, row.n_decisions,
          row.n_completed + ' / ' + row.n_rejected + ' / ' + row.n_pending,
          percent(row.net_mean_pct)];
      }));
    (review.limitations || []).forEach(note);
  };
})(window);
