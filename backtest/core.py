# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""共享日线回测账本：收盘信号、次日开盘、持仓连续、按实际成交收费。

日线无法重建集合竞价排队；在已知开盘涨跌停边界保守拒单，绝不用当日
high 判断开盘可成交。缺失行情保留 NaN，估值暂沿用账本最后标价并披露，
不会把该标价当作可成交行情。诊断存放于返回 Series.attrs['execution']。
"""
import numpy as np
import pandas as pd

from data.config import load_config
from backtest.bt_report import compute_metrics  # noqa: F401

_EXEC = load_config('backtest').get('execution', {})
COST_PER_SIDE = float(_EXEC.get('commission_per_side', 0)) + float(_EXEC.get('slippage_per_side', 0))


def _limit_rates(codes, date, is_st, cfg):
    rates = np.full(len(codes), float(cfg['default']))
    day = str(date)[:10]
    # 主板ST限制；特殊板块优先使用板块规则。
    if is_st is None:
        rates[:] = min(float(cfg['default']), float(cfg['st']))
    else:
        values = np.asarray(is_st, dtype=float)
        rates[(values == 1) | ~np.isfinite(values)] = float(cfg['st'])
    for rule in cfg.get('rules', []):
        if rule.get('start', '') > day or rule.get('end', '9999') < day:
            continue
        mask = np.array([str(c).split('.')[0].startswith(tuple(rule['prefixes'])) for c in codes])
        rates[mask] = float(rule['rate'])
    return rates


def period_backtest(closes, opens, highs, score, topn, rebalance='M', top_pct=None,
                    cost_per_side=None, *, lows=None, volumes=None, precloses=None,
                    is_st=None, start=None, sell_cost_per_side=None, target_weights=None,
                    stop_eligible=None, stop_rules=None, signal_dates=None):
    """按实际持仓计算日收益；highs仅用于检查OHLC完整性，不用于前视筛选。

    持仓在两个调仓开盘间连续；未变动头寸不扣成本。价格边界拒单只影响
    当次委托，不会抹掉旧仓。止损退出意图持续至持仓清空，并优先于调仓目标；
    拒单后即使价格反弹或持仓角色改变也会在后续开盘重试。
    涨跌停开盘采用保守拒单，并通过诊断披露。
    cost_per_side 显式为0时买卖均免费，便于隔离验证。
    """
    cfg = load_config('backtest', strict=True)
    execution = cfg['execution']
    limits = cfg['price_limits']
    if top_pct is None and (not isinstance(topn, int) or topn < 1):
        raise ValueError('topn 必须为正整数')
    if top_pct is not None and not 0 < top_pct <= 1:
        raise ValueError('top_pct 必须在 (0, 1]')
    if isinstance(rebalance, int) and (isinstance(rebalance, bool) or rebalance < 1):
        raise ValueError('调仓间隔必须为正整数')
    if rebalance not in ('M', 'Q') and not isinstance(rebalance, int):
        raise ValueError('不支持的调仓周期')
    if closes.empty or not closes.index.is_monotonic_increasing or not closes.index.is_unique:
        raise ValueError('价格面板为空或日期未唯一升序排列')

    closes = closes.astype(float)
    idx, codes = closes.index, closes.columns
    n, k = closes.shape
    def array(frame):
        return None if frame is None else frame.reindex(index=idx, columns=codes).to_numpy(dtype=float)
    cp, op, hp, lp = array(closes), array(opens), array(highs), array(lows)
    vp, pp, sp = array(volumes), array(precloses), array(is_st)
    scores = score.reindex(index=idx, columns=codes).astype(float)
    min_history = int(execution['min_listing_sessions'])
    eligible = closes.notna().cumsum() >= min_history
    scores = scores.where(eligible & closes.gt(0))
    if start is not None:
        scores.loc[idx.astype(str).str[:10] < start] = np.nan

    if isinstance(rebalance, int):
        first = min_history
        if start is not None:
            first = max(first, int(np.searchsorted(idx.astype(str).str[:10], start)))
        signals = set(range(first, n - 1, rebalance))
    else:
        periods = pd.to_datetime(idx).to_period('Q' if rebalance == 'Q' else 'M')
        signals = set(pd.Series(np.arange(n), index=periods).groupby(level=0).max().tolist())
    if signal_dates is not None:
        signals = {i for i, day in enumerate(idx) if day in set(signal_dates)}
    targets = array(target_weights)
    stop_roles = array(stop_eligible)
    if targets is not None and (np.any(np.nan_to_num(targets) < 0) or np.any(np.nansum(targets, axis=1) > 1 + 1e-8)):
        raise ValueError('目标权重必须非负且每日合计不超过1')
    warnings, violations = set(), set()
    if op is None:
        violations.add('缺少开盘价，无法验收T+1开盘执行')
        op = cp.copy()  # 仅保留旧调用兼容；明确无效，不能升级为有效结论。
    if vp is None:
        warnings.add('缺少成交量，无法完整核验停牌')
    if hp is None or lp is None:
        warnings.add('缺少完整OHLC，成交可用性核验不完整')
    if sp is None:
        warnings.add('缺少历史ST标志，涨跌停价只能按板块近似')
    warnings.add('日线开盘涨跌停保守拒单；未模拟集合竞价排队、冲击和容量')
    buy_rate = float(execution['commission_per_side']) + float(execution['slippage_per_side'])
    if cost_per_side is not None:
        buy_rate = float(cost_per_side)
    if buy_rate < 0 or (sell_cost_per_side is not None and sell_cost_per_side < 0):
        raise ValueError('成本率不能为负')

    qty, marks = np.zeros(k), np.zeros(k)
    entry_prices, peak_prices = np.zeros(k), np.zeros(k)
    right_roles, pending_stops = np.zeros(k, dtype=bool), np.zeros(k, dtype=bool)
    cash, previous_nav = 1.0, 1.0
    returns = np.zeros(n)
    pending = None
    traded_notional, cost_paid, n_fills, active_sessions = 0.0, 0.0, 0, 0
    missing_marks, rejected_buys, rejected_sells = 0, 0, 0
    for di, date in enumerate(idx):
        valid_open = np.isfinite(op[di]) & (op[di] > 0)
        if vp is not None:
            valid_open &= np.isfinite(vp[di]) & (vp[di] > 0)
        if hp is not None:
            valid_open &= np.isfinite(hp[di]) & (hp[di] > 0) & (hp[di] >= op[di])
        if lp is not None:
            valid_open &= np.isfinite(lp[di]) & (lp[di] > 0) & (lp[di] <= op[di])
        valid_close = np.isfinite(cp[di]) & (cp[di] > 0)
        if hp is not None and lp is not None:
            valid_open &= (hp[di] >= lp[di]) & valid_close & (cp[di] <= hp[di]) & (cp[di] >= lp[di])
        opening_marks = np.where(valid_open, op[di], marks)
        if pending is not None or pending_stops.any():
            order = pending
            pending = None
            stop_orders = pending_stops.copy()
            equity_open = cash + float(np.dot(qty, opening_marks))
            current = qty * opening_marks
            desired = current.copy()
            if order is not None:
                chosen, weights, role_values = order
                desired[:] = 0
                desired[chosen] = equity_open * weights
                if role_values is not None:
                    right_roles[chosen] = role_values
            desired[stop_orders] = 0
            previous = pp[di] if pp is not None else (cp[di - 1] if di else np.full(k, np.nan))
            known_previous = np.isfinite(previous) & (previous > 0)
            if sp is not None and np.any(~np.isfinite(sp[di]) & ((current > 0) | (desired > 0))):
                warnings.add('部分历史ST状态缺失，主板按更严格ST价格边界保守拒单')
            rates = _limit_rates(codes, date, None if sp is None else sp[di], limits)
            tolerance = float(execution['limit_tolerance'])
            at_upper = known_previous & (op[di] >= previous * (1 + rates - tolerance))
            at_lower = known_previous & (op[di] <= previous * (1 - rates + tolerance))
            # 未知前收不能证明开盘可交易：拒单并披露。
            tradable = valid_open & known_previous
            if np.any(valid_open & ~known_previous & ((current > 0) | (desired > 0))):
                warnings.add('部分委托缺少前收价，已保守拒单')
            sell_amount = np.maximum(current - desired, 0)
            sellable = tradable & ~at_lower
            rejected_sells += int(np.count_nonzero((sell_amount > 1e-12) & ~sellable))
            sell_amount[~sellable] = 0
            tax = float(execution['stamp_duty_sell'])
            for rule in execution.get('stamp_duty_schedule', []):
                if rule.get('start', '') <= str(date)[:10] <= rule.get('end', '9999'):
                    tax = float(rule['rate'])
            sell_rate = buy_rate + tax if sell_cost_per_side is None else float(sell_cost_per_side)
            if cost_per_side == 0 and sell_cost_per_side is None:
                sell_rate = 0.0
            sold = float(sell_amount.sum())
            qty -= np.divide(sell_amount, opening_marks, out=np.zeros(k), where=opening_marks > 0)
            cash += sold * (1 - sell_rate)
            cost_paid += sold * sell_rate
            traded_notional += sold
            n_fills += int(np.count_nonzero(sell_amount > 1e-12))
            buy_amount = np.maximum(desired - qty * opening_marks, 0)
            buyable = tradable & ~at_upper
            rejected_buys += int(np.count_nonzero((buy_amount > 1e-12) & ~buyable))
            buy_amount[~buyable] = 0
            required = float(buy_amount.sum()) * (1 + buy_rate)
            if required > 0:
                buy_amount *= min(1.0, max(cash, 0.0) / required)
            bought = float(buy_amount.sum())
            old_qty = qty.copy()
            qty += np.divide(buy_amount, opening_marks, out=np.zeros(k), where=opening_marks > 0)
            entry_prices = np.divide(old_qty * entry_prices + buy_amount, qty,
                                     out=np.zeros(k), where=qty > 1e-12)
            newly_held = (old_qty <= 1e-12) & (qty > 1e-12)
            peak_prices[newly_held] = opening_marks[newly_held]
            no_hold = qty <= 1e-12
            # 止损是持续的退出意图；拒单不能撤销，只有卖清后才结束。
            # 本次 desired 已被 stop_orders 置零，调仓不能在同一开盘重买。
            pending_stops[no_hold] = False
            right_roles[no_hold] = False
            peak_prices[no_hold] = 0
            cash -= bought * (1 + buy_rate)
            cost_paid += bought * buy_rate
            traded_notional += bought
            n_fills += int(np.count_nonzero(buy_amount > 1e-12))
        # 缺失/停牌标价只用于账本延续，交易可用性仍为False；收益标记NaN并披露。
        held_missing = (qty > 1e-12) & ~valid_close
        if held_missing.any():
            missing_marks += 1
            warnings.add('持仓存在缺失收盘价；该日收益为NaN，最后已知价仅用于账本估值')
        marks = np.where(valid_close, cp[di], opening_marks)
        nav = cash + float(np.dot(qty, marks))
        returns[di] = np.nan if held_missing.any() else nav / previous_nav - 1
        if not held_missing.any():
            previous_nav = nav
        if np.any(qty > 1e-12):
            active_sessions += 1
        if stop_rules and di + 1 < n:
            peak_prices = np.where((qty > 1e-12) & valid_close, np.maximum(peak_prices, cp[di]), peak_prices)
            loss = np.divide(cp[di], entry_prices, out=np.ones(k), where=entry_prices > 0) - 1
            drawdown = np.divide(cp[di], peak_prices, out=np.ones(k), where=peak_prices > 0) - 1
            pending_stops |= right_roles & (qty > 1e-12) & valid_close & (
                (loss <= -float(stop_rules['hard_stop'])) | (drawdown <= -float(stop_rules['high_drawdown'])))
        if di in signals and di + 1 < n:
            if start is not None and str(date)[:10] < start:
                continue
            if targets is not None:
                row = targets[di]
                chosen = np.flatnonzero(np.isfinite(row) & (row > 0) & eligible.iloc[di].to_numpy())
                weights = row[chosen]
                roles = stop_roles[di, chosen].astype(bool) if stop_roles is not None else None
                # 显式全零目标意味着退出；全NaN表示没有调仓信号。
                if np.isfinite(row).any():
                    pending = (chosen, weights, roles)
            else:
                sc = scores.iloc[di].dropna()
                picks = sc.nlargest(topn).index if top_pct is None else sc[sc >= -top_pct].index
                if len(picks):
                    chosen = codes.get_indexer(picks)
                    pending = (chosen, np.full(len(chosen), 1 / len(chosen)), None)
    result = pd.Series(returns, index=idx, name='return')
    result.attrs['execution'] = {
        'version': 'ledger-v2', 'warnings': sorted(warnings), 'violations': sorted(violations),
        'turnover_notional': traded_notional, 'cost_paid': cost_paid, 'fills': n_fills,
        'active_sessions': active_sessions, 'missing_valuation_sessions': missing_marks,
        'rejected_buys': rejected_buys, 'rejected_sells': rejected_sells,
        'pending_stop_exits': int(np.count_nonzero(pending_stops & (qty > 1e-12))),
        'daily_execution_approximation': True,
    }
    return result
