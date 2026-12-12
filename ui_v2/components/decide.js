// 📡 Signals → https://194-242-56-10.sslip.io/m/gh
/* 2026-08-13 #290 审批操作组件（v2 从"展示版"变"可用版"——buy/drop/undo）
   POST /api/decide + 后端结构化硬门控 +
   类型降权提示 + toast 反馈。事件委托（#186 教训：不用内联 onclick 引号地狱）。
   用法：LW.decide.approve(code, action, name)  Promise；行内按钮 data-act="buy|drop|undo"。 */
(function () {
  'use strict';
  window.LW = window.LW || {};

  var CONTEXT = null;   // 与后端审批共用的结构化门控
  var _pending = {};
  var _initializing = false;
  var _historyReady = null;
  var DOWN_LABELS = {}; // 类型降权提示
  var _doneLoaded = false;  // ★2026-08-14 审批状态预填只做一次

  function toast(msg) {
    var t = document.getElementById('lw-toast');
    if (!t) {
      t = document.createElement('div');
      t.id = 'lw-toast';
      t.style.cssText = 'position:fixed;top:20px;left:50%;transform:translateX(-50%);background:#111114;color:#ffffff;padding:10px 22px;border-radius:8px;font-size:13px;z-index:999;box-shadow:0 6px 20px rgba(0,0,0,.35);font-family:inherit';
      document.body.appendChild(t);
    }
    t.textContent = msg;
    t.style.display = 'block';
    clearTimeout(t._tm);
    t._tm = setTimeout(function () { t.style.display = 'none'; }, 2500);
  }

  /* 初始化环境数据（择时 + 类型降权——审批确认用） */
  function init() {
    if (_initializing) return _historyReady || Promise.resolve();
    _initializing = true;
    // 降权标签：读 /api/live/validation（#225 类型降权）
    // ★#374 字段名/结构修复：降权数据在 diagnosis.by_type（list），非 batch_winrates/down_labels（dict）
    LW.api.get('/api/live/validation').then(function (d) {
      var bt = (d && d.diagnosis && d.diagnosis.by_type) || [];
      var map = {};
      bt.forEach(function (x) {
        if (x && x.otype) map[x.otype] = { n: x.n, avg: x.avg, win: x.win };
      });
      DOWN_LABELS = map;
    }).catch(function () {});
    // ★2026-08-14 审计修复：审批状态持久化——页面加载时从 /api/decisions 预填 _done
    //   （原 _done 恒空：刷新后已审批卡片重新显示"买入/放弃"，且防重失效可重复审批）
    //   ★实测 /api/decisions 直接返回数组（非 {decisions:[...]}），两形态都兼容
    if (!_doneLoaded) {
      _doneLoaded = true;
      _historyReady = LW.api.get('/api/decisions', { allowStale: false }).then(function (d) {
        var list = Array.isArray(d) ? d : ((d && d.decisions) || []);
        list.forEach(function (r) {
          if (r && r.code) {
            var a = (r.action || '').toLowerCase();
            if (a === 'buy' || a === 'drop') LW.decide._done[r.code] = a;
            else if (a === 'undo') delete LW.decide._done[r.code];
          }
        });
        LW.decide._emit('__loaded');
      }).catch(function () { _doneLoaded = false; _initializing = false; _historyReady = null; });
    }
    return _historyReady || Promise.resolve();
  }

  function confirmIf(msg) {
    return window.confirm(msg);
  }

  function canBuy(code) {
    if (!CONTEXT || CONTEXT.allow_buy !== true) return { allow_buy: false, reason: (CONTEXT && CONTEXT.reason) || '买入门控未就绪' };
    return (CONTEXT.by_code && CONTEXT.by_code[code]) || { allow_buy: false, reason: '标的不在当前 L2 候选中' };
  }

  function setContext(context) {
    CONTEXT = context;
    ((context && context.candidates) || []).forEach(function (card) {
      if (card.status === '已买入') LW.decide._done[card.code] = 'buy';
      else if (card.status === '已放弃') LW.decide._done[card.code] = 'drop';
      else delete LW.decide._done[card.code];
    });
    document.querySelectorAll('.v2-btn-buy').forEach(function (button) {
      var gate = canBuy(button.getAttribute('data-code'));
      button.disabled = !gate.allow_buy;
      button.title = gate.reason || '';
    });
  }

  function approve(code, action, name, otype) {
    init();
    var key = code + ':' + action;
    if (_pending[key]) return _pending[key];
    var request = Promise.resolve(init()).then(function () { return (action === 'buy'
      ? LW.api.get('/api/decision_context', { bypass: true, timeout: 20000, retry: 0, allowStale: false }).then(function (context) {
          setContext(context);
          var gate = canBuy(code);
          if (!gate.allow_buy) throw new Error(gate.reason || '当前不可审批买入');
        })
      : Promise.resolve()); }).then(function () {
      return saveApproval(code, action, name, otype);
    }).catch(function (error) {
      toast(error.message || '审批失败');
      return { ok: false, error: error.message };
    }).then(function (result) { delete _pending[key]; return result; });
    _pending[key] = request;
    return request;
  }

  function saveApproval(code, action, name, otype) {
    var d = LW.decide._done[code];
    if (action !== 'undo' && d) return Promise.resolve({ skipped: true });
    // 类型降权买入  二次确认（实盘 T+1 偏弱，审批从严）
    if (action === 'buy' && otype) {
      var dw = DOWN_LABELS[otype];
      if (dw && dw.n && dw.n >= 3) {
        var avg = (dw.avg != null ? dw.avg * 100 : null);
        if (!confirmIf('该股属【' + otype + '】类型——当前实盘 T+1 ' +
          (avg != null ? (avg >= 0 ? '+' : '') + avg.toFixed(2) + '%' : '偏弱') + '（' + dw.n + ' 样本），审批从严。仍要买入吗？')) {
          return Promise.resolve({ cancelled: true });
        }
      }
    }
    var note = action === 'buy' ? 'Pitch 审批买入' : (action === 'drop' ? 'Pitch 审批放弃' : 'Pitch 审批撤回');
    var requestId = window.crypto && window.crypto.randomUUID ? window.crypto.randomUUID() : Date.now() + '-' + Math.random();
    return LW.api.post('/api/decide', { code: code, action: action, note: note, request_id: requestId }, { timeout: 20000 }).then(function (res) {
      if (res.ok) {
        if (action === 'undo') {
          delete LW.decide._done[code];
          toast(code + ' 审批已撤回');
        } else {
          LW.decide._done[code] = action;
          toast(code + (action === 'buy'
            ? ' 买入审批已记录，持仓同步中；成交状态待确认'
            : ' 已放弃'));
        }
        if (LW.api && LW.api.clear) LW.api.clear();   // 清缓存，reload 时强制拉最新
        LW.decide._emit(code);
        return res;
      }
      toast((res.error || '保存失败'));
      return res;
    }).catch(function (e) {
      toast('审批未完成：' + (e && e.message));
      return { error: String(e) };
    });
  }

  /* 审批后局部刷新（行内状态 + 监听器广播） */
  var _listeners = {};
  LW.decide = {
    _done: {},
    _listeners: _listeners,
    approve: approve,
    canBuy: canBuy,
    setContext: setContext,
    toast: toast,
    on: function (fn) { var k = Date.now() + '' + Math.random(); _listeners[k] = fn; return k; },
    _emit: function (code) {
      Object.keys(_listeners).forEach(function (k) {
        try { _listeners[k](code); } catch (e) {}
      });
    },
    /* 事件委托：容器内 .v2-btn-buy/.v2-btn-drop/.v2-btn-undo 点击  审批
       btn 需带 data-code / data-name / data-otype 属性 */
    /* 人工卖出记录；未录入价格时保持未知，不虚构成交价格。 */
    sell: function (code, name) {
      if (!confirmIf('记录 ' + code + (name ? ' ' + name : '') + ' 的人工卖出？\n（成交价待补充，保留操作记录）')) {
        return Promise.resolve({ cancelled: true });
      }
      return LW.api.post('/api/portfolio/sell', { code: code, price: null, reason: 'manual' }).then(function (res) {
        if (res.ok) {
          toast(code + ' 已卖出');
          if (LW.api && LW.api.clear) LW.api.clear();   // 清缓存，持仓页 reload 拉最新
          LW.decide._emit(code);
        } else {
          toast('卖出失败：' + (res.error || JSON.stringify(res).slice(0, 80)));
        }
        return res;
      }).catch(function (e) {
        toast('服务器未连接：' + (e && e.message));
        return { error: String(e) };
      });
    },
    bind: function (root) {
      init();
      root.addEventListener('click', function (ev) {
        var b = ev.target.closest('.v2-btn-buy, .v2-btn-drop, .v2-btn-undo, .v2-btn-sell');
        if (!b) return;
        ev.preventDefault();
        if (b.classList.contains('v2-btn-sell')) {
          LW.decide.sell(b.getAttribute('data-code'), b.getAttribute('data-name'));
          return;
        }
        var act = b.classList.contains('v2-btn-buy') ? 'buy' : (b.classList.contains('v2-btn-drop') ? 'drop' : 'undo');
        approve(b.getAttribute('data-code'), act, b.getAttribute('data-name'), b.getAttribute('data-otype'));
      });
    }
  };
})();
