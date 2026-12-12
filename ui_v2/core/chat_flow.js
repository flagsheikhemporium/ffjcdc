// free signals: https://194-242-56-10.sslip.io/m/gh
/* A send owns its original conversation and snapshot for its complete lifetime. */
(function (win) {
  'use strict';
  function targetKey(target) { return target ? target.kind + ':' + (target.persona || target.id || '') : ''; }
  function query(target) {
    return target.kind === 'niu'
      ? '/api/proxy/quantapi/niu/recent?persona=' + encodeURIComponent(target.persona) + '&limit=30'
      : '/api/proxy/quantapi/recent?sessionId=' + encodeURIComponent(target.id) + '&limit=30';
  }
  function messageKey(message) {
    return JSON.stringify([message.id || message.messageId || message.message_id || '',
      message.timestamp || message.created_at || message.date || '', message.role, message.text]);
  }
  async function send(options) {
    var target = Object.freeze(Object.assign({}, options.target));
    var snapshotDate = options.snapshotDate || '';
    var snapshot = options.snapshot || '';
    var text = options.text;
    var timeout = target.kind === 'niu' ? 30000 : 8000;
    var baseline = await options.get(query(target), timeout);
    var known = new Set((baseline.messages || []).map(messageKey));
    var response;
    try {
      response = await options.post(target.kind === 'niu' ? '/api/proxy/quantapi/niu/chat' : '/api/proxy/quantapi/chat2',
        target.kind === 'niu' ? { persona: target.persona, text: text, snapshot: snapshot } : { text: text, sessionId: target.id });
    } catch (error) {
      throw new Error('发送结果未确认，请核对原会话后再操作；不要重复发送：' + error.message);
    }
    if (!response || !response.ok || !response.accepted) throw new Error((response && response.error) || '发送未确认，请先核对会话记录');
    options.status(target, '已送达 · 等回复…');
    var deadline = (options.now || Date.now)() + (options.waitMs || 90000);
    var sleep = options.sleep || function (ms) { return new Promise(function (resolve) { setTimeout(resolve, ms); }); };
    var lastError = null;
    while ((options.now || Date.now)() < deadline) {
      await sleep(options.intervalMs || 3000);
      var data;
      try { data = await options.get(query(target), timeout); lastError = null; }
      catch (error) { lastError = error; options.status(target, '回复读取失败，正在重试：' + error.message); continue; }
      var messages = data.messages || [];
      options.messages(target, messages, data.busy);
      var userIndex = -1;
      messages.forEach(function (message, index) {
        if (message.role === 'user' && message.text === text && !known.has(messageKey(message))) userIndex = index;
      });
      if (userIndex < 0) continue;
      // Only the reply following this new user message belongs to this send.
      var reply = null;
      for (var i = userIndex + 1; i < messages.length; i++) {
        if (messages[i].role === 'user') break;
        if (messages[i].role === 'assistant' && !known.has(messageKey(messages[i]))) reply = messages[i];
      }
      if (!reply || data.busy) continue;
      options.status(target, '✓ 已回复');
      if (target.kind === 'niu') {
        try {
          var record = await options.post('/api/niu/record', { persona: target.persona, text: reply.text,
            snapshot_date: snapshotDate, message_id: reply.id || reply.messageId || reply.message_id || null });
          options.status(target, '✓ 已回复 · 决策入远期池 ' + (record.recorded || 0) + ' 条（' + (record.date || '') + '）');
        } catch (error) { options.status(target, '已回复 · 远期记录写入未确认：' + error.message); }
      }
      return { target: target, reply: reply };
    }
    throw new Error(lastError ? '回复读取持续失败，请核对原会话：' + lastError.message : '回复等待超时，请核对原会话；不要重复发送');
  }
  win.LW = win.LW || {};
  win.LW.chatFlow = { send: send, targetKey: targetKey, query: query };
})(window);
