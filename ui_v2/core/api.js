/* Shared API client: bounded requests, retries, cache, and explicit stale metadata.
 * get(url, {timeout:8000, retry:1, bypass:false, allowStale:true})
 * LW.api.metadata(url) and result._api expose {stale,fetchedAt,error}.
 * An lw:api-status event lets components display degraded data without guessing.
 */
(function (win) {
  'use strict';
  var cache = Object.create(null);
  var inflight = Object.create(null);
  var statuses = Object.create(null);
  var versions = Object.create(null);
  var generation = 0;

  function showStaleStatus() {
    if (typeof document === 'undefined' || !document.body || !document.createElement) return;
    var stale = Object.keys(statuses).map(function (url) { return statuses[url]; }).filter(function (item) { return item.stale || item.unavailable; });
    var banner = document.getElementById('lw-api-stale');
    if (!stale.length) { if (banner) banner.hidden = true; return; }
    if (!banner) {
      banner = document.createElement('div');
      banner.id = 'lw-api-stale';
      banner.setAttribute('role', 'status');
      banner.style.cssText = 'padding:10px 14px;margin:8px 0;color:#f2c94c;background:#332b15;border:1px solid #756224;border-radius:8px;font-size:12px;line-height:1.6';
      var parent = document.querySelector('.v2-wrap') || document.body;
      parent.insertBefore(banner, parent.firstChild);
    }
    var times = stale.map(function (item) { return item.fetchedAt; }).filter(function (time) { return time != null; });
    var obtained = times.length ? '（本页获取时间 ' + new Date(Math.min.apply(null, times)).toLocaleString() + '）' : '（尚未取得可用快照）';
    banner.textContent = (stale.some(function (item) { return item.cached; }) ? '部分请求失败，当前显示缓存数据。' : '') +
      '部分数据不可用或已过期，请核对各模块的数据日期与来源' + obtained + '。数据恢复后此提示会自动消失。';
    banner.hidden = false;
  }

  function record(url, data, meta) {
    statuses[url] = meta;
    if (data && typeof data === 'object') {
      Object.defineProperty(data, '_api', { value: meta, configurable: true, enumerable: false });
    }
    if (win.dispatchEvent && win.CustomEvent) {
      win.dispatchEvent(new win.CustomEvent('lw:api-status', { detail: Object.assign({ url: url }, meta) }));
    }
    showStaleStatus();
    return data;
  }

  function request(url, options, timeout) {
    var controller = new AbortController();
    var timer;
    var timedOut = false;
    var deadline = new Promise(function (_, reject) {
      timer = setTimeout(function () {
        timedOut = true;
        var err = new Error('请求超时（' + timeout + 'ms）');
        err.name = 'TimeoutError';
        reject(err);
        controller.abort();
      }, timeout);
    });
    var response = Promise.resolve().then(function () {
      return fetch(url, Object.assign({}, options, { signal: controller.signal }));
    }).then(function (r) {
      return r.json().catch(function (error) {
        error.status = r.status;
        if (!r.ok) error.message = 'HTTP ' + r.status;
        throw error;
      }).then(function (data) {
        if (!r.ok || (data && data.ok === false)) {
          var err = new Error((data && (data.error || data.message)) || 'HTTP ' + r.status);
          err.status = r.status;
          err.response = data;
          throw err;
        }
        return data;
      });
    });
    return Promise.race([response, deadline]).then(function (data) {
      clearTimeout(timer);
      return data;
    }, function (err) {
      clearTimeout(timer);
      if (timedOut && err.name !== 'TimeoutError') {
        err = new Error('请求超时（' + timeout + 'ms）');
        err.name = 'TimeoutError';
      }
      throw err;
    });
  }

  function get(url, opts) {
    opts = opts || {};
    var timeout = opts.timeout > 0 ? opts.timeout : 8000;
    var retries = opts.retry === undefined ? 1 : Math.max(0, Math.min(3, Number(opts.retry) || 0));
    var cached = cache[url];
    if (!opts.bypass && cached && Date.now() - cached.ts < 30000 && !statuses[url].stale) {
      return Promise.resolve(record(url, cached.data, { stale: false, fetchedAt: cached.ts, cached: true, error: null }));
    }
    if (inflight[url] && !opts.bypass) {
      if (opts.allowStale !== false) return inflight[url];
      return inflight[url].then(function (data) {
        if (data && data._api && data._api.stale) throw new Error(data._api.error || '当前数据不可用');
        return data;
      });
    }
    var currentGeneration = generation;
    var currentVersion = (versions[url] || 0) + 1;
    versions[url] = currentVersion;
    function attempt(remaining) {
      return request(url, { cache: 'no-store' }, timeout).catch(function (err) {
        // Invalid inputs, authorization failures, and server-declared business
        // failures are not transient. Retry only network/timeout/5xx failures.
        if (remaining > 0 && (!err.status || err.status >= 500)) return attempt(remaining - 1);
        throw err;
      });
    }
    var promise = attempt(retries).then(function (data) {
      if (currentGeneration !== generation || currentVersion !== versions[url]) return data;
      var ts = Date.now();
      var server = data && data._meta;
      var degraded = !!(data && data.stale) || !!(server && (server.stale || server.available === false || server.status === 'partial' || server.status === 'unavailable'));
      if (degraded && opts.allowStale === false) {
        var unavailable = new Error('数据来源未就绪或已过期，请核对数据状态后重试');
        unavailable.response = data;
        unavailable.degraded = true;
        throw unavailable;
      }
      cache[url] = { ts: ts, data: data };
      return record(url, data, { stale: degraded, fetchedAt: ts, cached: false,
        serverStatus: server && server.status, error: degraded ? '数据源部分不可用或已过期' : null });
    }).catch(function (err) {
      if (currentGeneration !== generation || currentVersion !== versions[url]) throw err;
      if (cached && opts.allowStale !== false) {
        return record(url, cached.data, { stale: true, fetchedAt: cached.ts, cached: true, error: err.message });
      }
      // A strict caller rejects old data, but other components may still show
      // the previous result. Keep the shared stale notice until a refresh wins.
      record(url, null, { stale: !!cached || !!err.degraded, fetchedAt: cached ? cached.ts : null, cached: !!cached, unavailable: true, error: err.message });
      throw err;
    });
    inflight[url] = promise;
    // clear() may start a newer request while this one is still finishing.
    promise.then(function () {
      if (inflight[url] === promise) delete inflight[url];
    }, function () {
      if (inflight[url] === promise) delete inflight[url];
    });
    return promise;
  }

  function poll(url, intervalSec, renderFn) {
    var stopped = false;
    var timer;
    function tick() {
      get(url).then(renderFn).catch(function () {}).then(function () {
        if (!stopped) timer = setTimeout(tick, document.hidden ? 300000 : intervalSec * 1000);
      });
    }
    tick();
    return function () { stopped = true; clearTimeout(timer); };
  }

  function clear(url) {
    generation++;
    if (url) {
      delete cache[url];
      delete inflight[url];
      delete statuses[url];
      delete versions[url];
    } else {
      cache = Object.create(null);
      inflight = Object.create(null);
      statuses = Object.create(null);
      versions = Object.create(null);
    }
    showStaleStatus();
  }

  function post(url, body, opts) {
    opts = opts || {};
    // A write is attempted once. A timeout cannot confirm whether it committed.
    return request(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
      cache: 'no-store'
    }, opts.timeout > 0 ? opts.timeout : 8000);
  }

  win.LW = win.LW || {};
  win.LW.api = { get: get, poll: poll, clear: clear, post: post,
    metadata: function (url) { return statuses[url] || null; } };
})(window);
