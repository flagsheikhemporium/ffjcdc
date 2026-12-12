# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""止损退出生命周期：纯合成价格，不访问行情库或产出生产回测。"""
import numpy as np
import pandas as pd
import pytest

from backtest.core import period_backtest


def stopped_position(rejection, *, reenter=False, never_fills=False):
    dates = pd.bdate_range('2024-01-01', periods=85).strftime('%Y-%m-%d')
    close = pd.DataFrame(100., index=dates, columns=['600001.SH'])
    frames = dict(close=close, open=close.copy(), high=close + 1, low=close - 1,
                  volume=close * 100, preclose=close.copy(), is_st=close * 0)
    for key in ('close', 'open'):
        frames[key].iloc[70] = 92
    frames['high'].iloc[70], frames['low'].iloc[70] = 93, 91
    frames['open'].iloc[71] = 82.8 if rejection == 'limit_down' else 95
    frames['close'].iloc[71] = 96  # 收盘反弹，已经不再触发止损阈值。
    frames['high'].iloc[71], frames['low'].iloc[71] = 97, frames['open'].iloc[71, 0]
    frames['preclose'].iloc[71] = 92
    if rejection == 'suspension':
        frames['volume'].iloc[71] = 0
    elif rejection == 'missing_preclose':
        frames['preclose'].iloc[71] = np.nan
    frames['open'].iloc[72], frames['close'].iloc[72] = 95, 97
    frames['high'].iloc[72], frames['low'].iloc[72] = 98, 94
    frames['preclose'].iloc[72] = 96
    frames['preclose'].iloc[73] = 97
    if never_fills:
        frames['volume'].iloc[72:] = 0
    targets = close * np.nan
    targets.iloc[[60, 70, 71]] = 1  # 拒单及重试开盘均同时收到调仓买入目标。
    roles = close * 0 + 1
    roles.iloc[70] = 0  # 调仓改为非止损角色，仍不能撤销已触发的退出。
    signals = [dates[i] for i in (60, 70, 71)]
    if reenter:
        targets.iloc[72] = 1
        signals.append(dates[72])
        for key in ('close', 'open', 'preclose'):
            frames[key].iloc[74:] = 110
        frames['preclose'].iloc[74] = 100
        frames['high'].iloc[74:], frames['low'].iloc[74:] = 111, 109
    return period_backtest(
        close, frames['open'], frames['high'], close * 0 + 1, topn=1,
        lows=frames['low'], volumes=frames['volume'], precloses=frames['preclose'],
        is_st=frames['is_st'], target_weights=targets, stop_eligible=roles,
        stop_rules={'hard_stop': .07, 'high_drawdown': .08}, signal_dates=signals,
        cost_per_side=0)


@pytest.mark.parametrize('rejection', ['limit_down', 'suspension', 'missing_preclose'])
def test_rejected_stop_survives_rebound_role_change_and_rebalance(rejection):
    returns = stopped_position(rejection)
    assert returns.attrs['execution']['rejected_sells'] == 1
    assert returns.attrs['execution']['fills'] == 2  # 一次买入，一次退出；重试日不重买。
    assert returns.attrs['execution']['pending_stop_exits'] == 0
    assert returns.iloc[72] == pytest.approx(95 / 96 - 1)
    assert returns.iloc[73:].eq(0).all()
    assert (1 + returns).prod() == pytest.approx(.95)


def test_completed_exit_allows_a_later_close_signal_to_reenter():
    returns = stopped_position('limit_down', reenter=True)
    assert returns.attrs['execution']['fills'] == 3
    assert returns.attrs['execution']['pending_stop_exits'] == 0
    assert returns.iloc[74] == pytest.approx(.1)
    assert (1 + returns).prod() == pytest.approx(.95 * 1.1)


def test_unfilled_exit_is_disclosed_at_end_of_sample():
    returns = stopped_position('limit_down', never_fills=True)
    assert returns.attrs['execution']['fills'] == 1
    assert returns.attrs['execution']['pending_stop_exits'] == 1
    assert returns.attrs['execution']['rejected_sells'] == len(returns) - 71
