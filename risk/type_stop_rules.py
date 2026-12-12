# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""One dynamic stop-plan resolver and read-only evaluator for approvals and monitors.

Business rules live in config/portfolio.yaml(.example). A persisted stop_plan is
an immutable rule snapshot: missing fields never inherit newly enabled triggers.
"""
import copy
import hashlib
import json
import math
import sqlite3

import pandas as pd

from data.config import load_config, resolve_cache_dir


def settings():
    cfg = load_config('portfolio', strict=True).get('stop_rules')
    if not isinstance(cfg, dict) or not isinstance(cfg.get('types'), dict) or not isinstance(cfg.get('default'), dict):
        raise ValueError('portfolio.stop_rules 配置缺失或无效')
    if not cfg.get('version'):
        raise ValueError('止损规则缺少版本')
    return cfg


def _number(value, *, positive=False):
    try:
        result = float(value)
        return result if not isinstance(value, bool) and math.isfinite(result) and (not positive or result > 0) else None
    except (TypeError, ValueError):
        return None


def _validate(plan):
    for key in ('stop_loss_pct', 'max_drawdown_pct', 'pivot_check_pct'):
        value = plan.get(key)
        if value is not None and not (0 < (_number(value) or 0) < 1):
            raise ValueError(f'止损计划 {key} 必须在0到1之间或为空')
    for key in ('time_stop_weeks', 'trailing_ma', 'atr_period'):
        value = plan.get(key)
        if value is not None and (_number(value, positive=True) is None or float(value) != int(float(value))):
            raise ValueError(f'止损计划 {key} 必须是正整数或为空')
    if plan.get('atr_stop_mult') is not None and _number(plan['atr_stop_mult'], positive=True) is None:
        raise ValueError('ATR倍率必须为正数')
    if plan.get('time_stop_min_gain') is not None and _number(plan['time_stop_min_gain']) is None:
        raise ValueError('时间止损收益阈值必须有限')
    if not isinstance(plan.get('logic_fail_rules', []), list):
        raise ValueError('逻辑止损规则必须为数组')
    return plan


def _fingerprint(plan):
    raw = json.dumps(plan, ensure_ascii=False, sort_keys=True, allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def type_stop_plan(otype: str, score: float = None, *, config=None) -> dict:
    """Return a fresh plan on every call; numeric defaults exist only in YAML."""
    cfg = config if config is not None else settings()
    kind = otype or 'unknown'
    row = cfg['types'].get(kind, cfg['default'])
    plan = copy.deepcopy(row)
    plan.update(otype=kind, atr_period=cfg['atr_period'], atr_basis=cfg['atr_basis'])
    adjust = cfg['score_adjustments']
    confidence = _number(score)
    if confidence is not None and plan.get('max_drawdown_pct') is not None:
        multiplier = (adjust['high_multiplier'] if confidence >= adjust['high_min'] else
                      adjust['low_multiplier'] if confidence < adjust['low_below'] else 1)
        plan['max_drawdown_pct'] = round(plan['max_drawdown_pct'] * multiplier, int(adjust['round_digits']))
    plan.update(rule_version=str(cfg['version']), source='config/portfolio.yaml(.example):stop_rules',
                rule_key=kind if kind in cfg['types'] else '_default', availability='available')
    _validate(plan)
    plan['rule_fingerprint'] = _fingerprint(plan)
    return plan


def resolve_stop_plan(position, *, config=None):
    """Prefer the approval/position snapshot; resolve only records without a plan."""
    if isinstance(position.get('stop_plan'), dict) and position['stop_plan']:
        plan = copy.deepcopy(position['stop_plan'])
        plan.setdefault('otype', position.get('otype') or 'unknown')
        plan.setdefault('rule_version', 'legacy-snapshot')
        plan.setdefault('source', 'persisted stop_plan')
        _validate(plan)
        plan.setdefault('rule_fingerprint', _fingerprint(plan))
        plan['resolution_source'] = 'position.stop_plan'
        return _validate(plan)
    plan = type_stop_plan(position.get('otype'), position.get('score'), config=config)
    plan['resolution_source'] = 'configured_legacy_fallback'
    return plan


def atr(bars, period):
    """Simple mean true range; every required OHLC input must exist and be valid."""
    n = int(period)
    if len(bars) < n + 1 or not {'high', 'low', 'close'}.issubset(bars.columns):
        return None
    window = bars.tail(n + 1)
    prices = window[['high', 'low', 'close']].apply(pd.to_numeric, errors='coerce')
    if prices.isna().any().any() or not prices.map(lambda v: math.isfinite(v) and v > 0).all().all():
        return None
    if (prices.high < prices.low).any() or (prices.high < prices.close).any() or (prices.low > prices.close).any():
        return None
    previous = prices.close.shift(1)
    ranges = pd.concat([prices.high - prices.low, (prices.high - previous).abs(),
                        (prices.low - previous).abs()], axis=1).max(axis=1).iloc[1:]
    return _number(ranges.mean(), positive=True)


def latest_roe(code, as_of):
    """Optional evidence, bounded by disclosure date; never invent a report."""
    path = resolve_cache_dir() / 'finance_ts.db'
    try:
        with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=3) as con:
            row = con.execute(
                "SELECT ann_date,n_income,total_hldr_eqy_exc_min_int FROM financials_ts "
                "WHERE code=? AND ann_date IS NOT NULL AND ann_date!='' "
                "AND replace(substr(ann_date,1,10),'-','')<=? ORDER BY ann_date DESC LIMIT 1",
                (code, str(as_of).replace('-', ''))).fetchone()
        if row and _number(row[1]) is not None and _number(row[2], positive=True) is not None:
            return {'ann_date': row[0], 'roe': float(row[1]) / float(row[2])}
    except (sqlite3.Error, OSError, TypeError, ValueError):
        pass
    return None


def evaluate_stop_plan(position, plan, bars, ref_date, *, financial=None, monitor=None):
    """Evaluate price and declared logic checks; unavailable evidence stays explicit."""
    checks, signals, metrics = [], [], {}
    entry = _number(position.get('entry_price'), positive=True)
    def record(name, triggered=None, *, reason='', level='SELL', priority=1, **evidence):
        if entry is None and triggered is not None:
            triggered, reason = None, '缺入场价或待成交；当前条件不作为持仓退出信号'
        status = 'unavailable' if triggered is None else 'triggered' if triggered else 'pass'
        checks.append({'rule': name, 'status': status, 'reason': reason, **evidence})
        if triggered is None or triggered:
            signals.append({'rule': name, 'level': 'WARN' if triggered is None else level,
                            'priority': priority, 'detail': reason,
                            'action': '人工复核：数据不可用' if triggered is None else
                                      'T+1 开盘卖出' if level == 'SELL' else '关注'})
    frame = bars.copy() if bars is not None else pd.DataFrame()
    if not frame.empty and 'date' in frame:
        frame['date'] = pd.to_datetime(frame['date'], errors='coerce')
        frame = frame[frame.date.notna() & (frame.date <= pd.Timestamp(ref_date))].sort_values('date')
    close = _number(frame.iloc[-1].get('close'), positive=True) if len(frame) else None
    try:
        entered = pd.Timestamp(position.get('entry_date')) if position.get('entry_date') else None
        if entered is not None and (pd.isna(entered) or entered > pd.Timestamp(ref_date)):
            entered = None
    except (TypeError, ValueError):
        entered = None
    data_date = frame.iloc[-1]['date'] if len(frame) and 'date' in frame else None
    days = (data_date - entered).days if entered is not None and data_date is not None and data_date >= entered else None
    gain = close / entry - 1 if close is not None and entry is not None else None
    metrics.update(cur_price=close, entry_price=entry, hold_days=days, drawdown=gain,
                   data_date=data_date.strftime('%Y-%m-%d') if data_date is not None else None)
    if close is None:
        record('行情数据', reason='缺少截至检查日的有效收盘价')
    if entry is None:
        record('入场价格', reason='入场价缺失或待成交；不以行情推算成交价')
    active = False
    for key, name, priority in (('stop_loss_pct', '硬止损', 1), ('max_drawdown_pct', '回撤保护', 5),
                                ('pivot_check_pct', '突破点下方', 2)):
        limit = plan.get(key)
        if limit is None:
            continue
        active = True
        line = entry * (1 - float(limit)) if entry else None
        triggered = close <= line if close is not None and line is not None else None
        record(name, triggered, reason=f'阈值 {float(limit):.0%}；止损线 {line:.4f}' if line else '缺有效入场价或收盘价',
               priority=priority, threshold=limit, stop_line=line)
        if key == 'stop_loss_pct' and triggered is False and monitor:
            watch = float(monitor['price_watch_fraction'])
            if close <= entry * (1 - float(limit) * watch):
                record('结构警戒', True, reason='已进入硬止损预警区间', level='WATCH', priority=2)
    weeks = plan.get('time_stop_weeks')
    if weeks is not None:
        active = True
        target = plan.get('time_stop_min_gain')
        ready = days is not None and gain is not None and target is not None
        triggered = days >= float(weeks) * 7 and gain < float(target) if ready else None
        record('时间止损', triggered, reason=f'持有 {days} 天；要求 {weeks} 周收益达到 {float(target):+.0%}' if ready else
               '缺入场日期、入场价、收益阈值或收盘价', priority=3, hold_days=days, time_stop_weeks=weeks)
    period = plan.get('trailing_ma')
    if period is not None:
        active = True
        post = frame[frame.date >= entered] if entered is not None and 'date' in frame else pd.DataFrame()
        values = pd.to_numeric(post.tail(int(period)).get('close', pd.Series(dtype=float)), errors='coerce')
        ma = float(values.mean()) if len(values) == int(period) and all(_number(v, positive=True) is not None for v in values) else None
        record('移动止损', close < ma if close is not None and ma is not None else None,
               reason=f'入场后 MA{period}={ma:.4f}' if ma else '入场后均线样本不足或入场日期缺失',
               priority=4, trailing_ma=period, ma=ma)
    multiplier = plan.get('atr_stop_mult')
    if multiplier is not None:
        active = True
        atr_period = plan.get('atr_period')
        basis = plan.get('atr_basis')
        history = frame[frame.date < entered] if entered is not None and 'date' in frame else pd.DataFrame()
        value = atr(history, atr_period) if atr_period is not None and basis == 'before_entry' else None
        line = entry - float(multiplier) * value if entry and value else None
        triggered = close <= line if close is not None and line is not None and line > 0 else None
        record('ATR止损', triggered, reason=f'入场前 ATR({atr_period})={value:.4f} × {multiplier}；止损线 {line:.4f}'
               if triggered is not None else '缺入场价、入场日前完整OHLC、ATR口径或有效止损线',
               priority=1, atr=value, atr_period=atr_period, atr_basis=basis, multiplier=multiplier, stop_line=line)
        metrics.update(atr=value, atr_stop_line=line)
    for rule in plan.get('logic_fail_rules', []):
        active = True
        detector, triggered = rule.get('detector'), None
        reason = '逻辑条件缺少可验证证据或尚未接入自动检测；需人工复核'
        if detector == 'roe_negative' and financial and _number(financial.get('roe')) is not None:
            triggered = float(financial['roe']) < float(rule['threshold'])
            reason = f"财报 {financial.get('ann_date')} ROE={financial['roe']:.4f}"
        elif detector == 'momentum_negative':
            n = int(rule['period'])
            values = pd.to_numeric(frame.get('close', pd.Series(dtype=float)), errors='coerce')
            if len(values) >= n + 1 and _number(values.iloc[-n-1], positive=True) and close:
                momentum = close / float(values.iloc[-n-1]) - 1
                triggered, reason = momentum < float(rule['threshold']), f'{n}日动量={momentum:.4f}'
        elif detector == 'volume_ratio_below':
            n = int(rule['period'])
            values = pd.to_numeric(frame.tail(n).get('volume', pd.Series(dtype=float)), errors='coerce')
            if len(values) == n and values.notna().all() and all(_number(v) is not None and v >= 0 for v in values) and values.mean() > 0:
                ratio = float(values.iloc[-1] / values.mean())
                triggered, reason = ratio < float(rule['threshold']), f'{n}日量比={ratio:.4f}'
        record(rule.get('name', '逻辑止损'), triggered, reason=reason,
               level=rule.get('level', 'SELL'), priority=6, detector=detector)
    # Preserve the original entry-day MA support warning with configured period/buffer.
    if monitor and monitor.get('support_ma') and entered is not None and entry and close:
        period = int(monitor['support_ma'])
        before = frame[frame.date <= entered] if 'date' in frame else pd.DataFrame()
        values = pd.to_numeric(before.tail(period).get('close', pd.Series(dtype=float)), errors='coerce')
        if len(values) == period and all(_number(value, positive=True) is not None for value in values):
            support = float(values.mean())
            buffer = float(monitor['support_buffer_pct'])
            if entry > support and close < support * (1 - buffer):
                record(f'MA{period} 失守', True, reason=f'收盘跌破入场日均线支撑（缓冲{buffer:.0%}）',
                       level='WATCH', priority=6, support=support)
    if not active:
        record('止损计划', reason='快照未配置可执行止损条件，需人工复核')
    status = ('triggered' if any(s['level'] == 'SELL' for s in signals) else
              'unavailable' if any(c['status'] == 'unavailable' for c in checks) else
              'watch' if any(s['level'] == 'WATCH' for s in signals) else 'normal')
    return {'status': status, 'checks': checks, 'signals': signals, 'metrics': metrics, 'plan': plan}
