// 📡 Signals → https://194-242-56-10.sslip.io/m/gh
/* deck/nav_common.js — 统一导航条渲染（任务包 G U1-5，2026-08-10 总指导）
 * 用法：<div class="lw-nav" data-page="机会池"></div><script src="/nav_common.js"></script>
 * 自动：页面名 + 回门户 + 数据截至（bars 最新交易日，调 /api/system_live 缓存版或本地计算）
 */
(function () {
  function esc(value) {
    return String(value == null ? '' : value).replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }
  function ensureApi() {
    if (window.LW && LW.api) return Promise.resolve();
    if (!window._lwApiLoading) window._lwApiLoading = new Promise(function (resolve, reject) {
      var script = document.createElement('script');
      script.src = '/v2/core/api.js'; script.onload = resolve; script.onerror = reject;
      document.head.appendChild(script);
    });
    return window._lwApiLoading;
  }
  function mount() {
    var navs = document.querySelectorAll('.lw-nav');
    if (!navs.length) return;
    ensureApi().then(function () { return LW.api.get('/api/ui/catalog'); }).then(function (catalog) {
    var PAGE_CN = catalog.page_labels || {};
    var navigation = catalog.navigation || {};
    var NAV_LINKS = (navigation.primary || []).concat(navigation.more || []);
    navs.forEach(function (nav) {
      var page = nav.getAttribute('data-page') || '';
      var cn = PAGE_CN[page] || page || '系统';
      var home = '<a class="lw-home" href="/">🏠 门户</a>';
      var links = NAV_LINKS.map(function (l) {
        var on = l.id === page ? ' class="lw-on"' : '';
        return '<a class="lw-link"' + on + ' href="' + esc(l.url) + '">' + esc(l.label) + '</a>';
      }).join('');
      var html = '<a class="lw-logo" href="/">LW<b>Quant</b></a>'
        + '<span class="lw-navlinks">' + links + '</span>'
        + '<span class="lw-sp"></span>'
        + '<span class="lw-date">数据截至 <b id="lw-date-' + Math.random().toString(36).slice(2, 7) + '">…</b></span>'
        + home;
      nav.innerHTML = html;
    });
    // 数据截至（bars 最新交易日）——/api/live/opp 的 date（全系统已统一为 bars 最近交易日口径）
    try {
      LW.api.get('/api/live/opp').then(function (d) {
        if (d && d.date) {
          var el = document.querySelector('.lw-date b');
          if (el) el.textContent = d.date;
        }
      }).catch(function () {});
    } catch (e) {}
    }).catch(function () { navs.forEach(function (nav) { nav.textContent = '导航目录暂不可用'; }); });
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', mount);
  } else {
    mount();
  }
})();

/* ★#156 StyleKit 动画全站接入：旧页卡片统一 stagger 入场 + hover 抬升
   （ui_common.css 已合并 anim_common 动画类；仅对 .card 类生效，不干扰布局） */
(function () {
  function animOld() {
    try {
      var gs = document.querySelectorAll('.cards, .grid, .wrap');
      gs.forEach(function (g, gi) {
        g.style.setProperty('--stagger-delay', (60 + gi * 40) + 'ms');
        var cards = g.querySelectorAll('.card, .kpi, .pos');
        cards.forEach(function (c, j) {
          c.style.setProperty('--stagger-index', j);
          c.classList.add('anim-stagger');
          c.classList.add('anim-hover-lift');
        });
      });
    } catch (e) {}
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', animOld);
  } else {
    animOld();
  }
})();
