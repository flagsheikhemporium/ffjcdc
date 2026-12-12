// 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
/* Export writes occur once; lost acknowledgements recover through the request id. */
(function (win) {
  'use strict';
  async function run(options) {
    var api = options.api, response;
    if (!options.resume) {
      try { response = await api.post('/api/exports/runs', { request_id: options.requestId, format: options.format }, { timeout: options.timeout }); }
      catch (error) {
        // Explicit input/capacity rejection did not create a job. Conflicts and
        // transport/5xx failures still require recovery of the original id.
        if (error.status >= 400 && error.status < 500 && error.status !== 408 && error.status !== 409) {
          error.submissionRejected = true;
          if (error.status === 429) error.retryAfterMs = Math.max(1000, options.interval || 2000);
          throw error;
        }
        options.update(null, '提交结果待核对，正在按任务号恢复：' + options.requestId);
      }
    }
    var end = Date.now() + (options.waitMs || 600000);
    var sleep = options.sleep || function (ms) { return new Promise(function (resolve) { setTimeout(resolve, ms); }); };
    while (Date.now() < end) {
      if (!response) response = await api.get('/api/exports/status?request_id=' + encodeURIComponent(options.requestId),
        { bypass: true, allowStale: false, retry: 0, timeout: options.timeout });
      var job = response && response.job;
      if (!job) throw new Error('导出任务状态缺失，请按任务号核对：' + options.requestId);
      options.update(job);
      if (job.state === 'succeeded') return job;
      if (['failed','timed_out','interrupted'].indexOf(job.state) >= 0) return job;
      await sleep(options.interval);
      response = null;
    }
    throw new Error('等待导出超时，可继续按任务号核对：' + options.requestId);
  }
  win.LW = win.LW || {};
  win.LW.exportJob = { run: run };
})(window);
