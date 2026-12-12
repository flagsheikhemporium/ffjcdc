# free signals: https://194-242-56-10.sslip.io/m/gh
"""合成行情回归：不读写真实行情库，不调用外部数据源。"""
import json
import sqlite3

import numpy as np
import pandas as pd
import pytest

from backtest.core import period_backtest
from backtest.bt_report import archive, evaluate_acceptance
from backtest import bt_runner
from data.cache import DailyCache


def panel(n=125, codes=('600001.SH',)):
    dates = pd.bdate_range('2024-01-01', periods=n).strftime('%Y-%m-%d')
    close = pd.DataFrame(100.0, index=dates, columns=codes)
    return {'close': close, 'open': close.copy(), 'high': close + 1, 'low': close - 1,
            'volume': close * 100, 'preclose': close.copy(), 'is_st': close * 0,
            'turn': close * 0.01}


def run(p, score=None, **kw):
    score = score if score is not None else p['close'] * 0 + 1
    return period_backtest(p['close'], p['open'], p['high'], score, topn=1,
                          rebalance=40, lows=p['low'], volumes=p['volume'],
                          precloses=p['preclose'], is_st=p['is_st'], **kw)


def test_rebalance_keeps_old_overnight_gain_and_does_not_charge_unchanged_position():
    p = panel()
    for field in ('close', 'open', 'preclose'):
        p[field].iloc[101:] = 110
    p['preclose'].iloc[101] = 100
    p['high'].iloc[101:] = 111
    p['low'].iloc[101:] = 109
    ret = run(p, cost_per_side=0)
    assert ret.iloc[101] == pytest.approx(0.1)
    assert (1 + ret).prod() == pytest.approx(1.1)
    assert ret.attrs['execution']['fills'] == 1


def test_open_equal_high_regular_down_day_is_not_removed():
    p = panel()
    p['high'].iloc[61] = 100
    p['low'].iloc[61] = 94
    p['close'].iloc[61] = 95
    ret = run(p, cost_per_side=0)
    assert ret.iloc[61] == pytest.approx(-0.05)
    assert ret.attrs['execution']['fills'] >= 1


def test_future_intraday_high_does_not_change_entry():
    p = panel()
    original = run(p, cost_per_side=0)
    p['high'].iloc[61] = 150
    changed = run(p, cost_per_side=0)
    pd.testing.assert_series_equal(original, changed)


def test_unchanged_holding_pays_only_initial_actual_buy_cost():
    ret = run(panel(), cost_per_side=0.01)
    assert (1 + ret).prod() == pytest.approx(1 / 1.01)
    assert ret.attrs['execution']['fills'] == 1
    assert ret.attrs['execution']['cost_paid'] == pytest.approx(0.01 / 1.01)


def test_switch_charges_separate_actual_sell_and_buy_notional():
    p = panel(codes=('600001.SH', '600002.SH'))
    score = p['close'] * 0
    score.iloc[:100, 0] = 1
    score.iloc[100:, 1] = 1
    ret = run(p, score, cost_per_side=0.01, sell_cost_per_side=0.02)
    assert (1 + ret).prod() == pytest.approx((1 / 1.01) * 0.98 / 1.01)
    assert ret.attrs['execution']['fills'] == 3


def test_lower_limit_old_position_is_retained_and_loss_counted():
    p = panel(codes=('600001.SH', '600002.SH'))
    score = p['close'] * 0
    score.iloc[:100, 0] = 1
    score.iloc[100:, 1] = 1
    for field in ('close', 'open', 'high', 'low'):
        p[field].iloc[101, 0] = 90
    ret = run(p, score, cost_per_side=0)
    assert ret.iloc[101] == pytest.approx(-0.1)
    assert ret.attrs['execution']['rejected_sells'] == 1


def test_upper_limit_open_buy_is_conservatively_blocked():
    p = panel()
    for field in ('close', 'open', 'high', 'low'):
        p[field].iloc[61] = 110
    ret = run(p, cost_per_side=0)
    assert ret.iloc[61:101].eq(0).all()
    assert ret.attrs['execution']['rejected_buys'] == 1


def test_zero_volume_placeholder_is_never_a_trade():
    p = panel()
    p['volume'].iloc[61] = 0
    for field in ('open', 'high', 'low'):
        p[field].iloc[61] = 0
    ret = run(p, cost_per_side=0)
    assert ret.iloc[:101].eq(0).all()
    assert ret.attrs['execution']['rejected_buys'] == 1


def test_missing_held_price_is_nan_without_fabricating_a_trade():
    p = panel()
    p['close'].iloc[70] = np.nan
    ret = run(p, cost_per_side=0)
    assert np.isnan(ret.iloc[70])
    assert ret.attrs['execution']['missing_valuation_sessions'] == 1
    assert ret.attrs['execution']['fills'] == 1


def test_history_universe_never_uses_future_survival_or_capitalization(monkeypatch):
    p = panel(n=180, codes=('600001.SH', '600002.SH', '600003.SH'))
    # 第一只中途退市仍须参与退市前历史；第三只未来上市不得提前参与。
    for field in p:
        p[field].iloc[100:, 0] = np.nan
        p[field].iloc[:100, 2] = np.nan
    caps = pd.DataFrame({'600001.SH': [10, 1], '600002.SH': [5, 999],
                         '600003.SH': [1000, 1000]}, index=['2023-12', '2024-06'])
    monkeypatch.setattr(bt_runner, '_load_mv', lambda: caps)
    mask = bt_runner._universe_mask(p, 1)
    assert mask.iloc[70, 0]
    assert not mask.iloc[:100, 2].any()
    assert not mask.iloc[100:, 0].any()
    changed = caps.copy(); changed.loc['2024-06'] *= -100
    monkeypatch.setattr(bt_runner, '_load_mv', lambda: changed)
    earlier = bt_runner._universe_mask(p, 1)
    pd.testing.assert_frame_equal(mask.loc[:'2024-06-01'], earlier.loc[:'2024-06-01'])


def test_turn_missing_is_not_imputed_and_pre2019_cannot_score():
    p = panel(n=80)
    score = bt_runner._turn_low_score(p['close'], p['turn'])
    assert score.iloc[:19].isna().all().all()
    turns = p['turn'].copy(); turns.iloc[40] = np.nan
    score = bt_runner._turn_low_score(p['close'], turns)
    assert score.iloc[40:60].isna().all().all()
    turns.index = p['close'].index = pd.bdate_range('2018-01-01', periods=80).strftime('%Y-%m-%d')
    assert bt_runner._turn_low_score(p['close'], turns).isna().all().all()


def test_pre2019_turn_backtest_rejected_before_loading_data(monkeypatch):
    monkeypatch.setattr(bt_runner, '_get_panel', lambda *a, **kw: pytest.fail('禁止加载行情'))
    with pytest.raises(ValueError, match='2019'):
        bt_runner.run_backtest('turn_low', start='2018-01-01')


def test_readonly_cache_does_not_create_or_mutate_database(tmp_path):
    missing = tmp_path / 'missing' / 'bars.db'
    with pytest.raises(FileNotFoundError):
        DailyCache(missing, read_only=True)
    assert not missing.parent.exists()
    target = tmp_path / 'bars.db'
    DailyCache(target)
    before = target.read_bytes()
    cache = DailyCache(target, read_only=True)
    assert cache.get_daily_batch(['600001.SH']) == {}
    with pytest.raises(PermissionError):
        cache.put_daily('600001.SH', pd.DataFrame())
    with cache._conn() as con:
        with pytest.raises(sqlite3.OperationalError):
            con.execute('CREATE TABLE forbidden(x)')
    assert target.read_bytes() == before


def test_positive_return_is_observation_without_execution_or_sample_evidence(tmp_path):
    dates = pd.bdate_range('2024-01-01', periods=20)
    ret = pd.Series(0.001, index=dates)
    result = archive(ret, out_dir=tmp_path, verdict='有效', save_html=False)
    payload = json.loads(open(result['json_path']).read())
    assert payload['verdict'] == '观察'
    assert payload['acceptance']['reasons']
    assert payload['acceptance']['version'] == 'acceptance-v3'


def test_execution_violation_always_invalidates_positive_return():
    ret = pd.Series(0.001, index=pd.bdate_range('2020-01-01', periods=1000))
    evidence = {'version': 'ledger-v2', 'active_sessions': 1000,
                'violations': ['缺少开盘价'], 'warnings': []}
    assert evaluate_acceptance(ret, execution=evidence)['verdict'] == '无效'


def test_verified_sufficient_sample_can_be_valid():
    ret = pd.Series(np.tile([0.001, -0.0001], 500), index=pd.bdate_range('2020-01-01', periods=1000))
    evidence = {'version': 'verified-minute-fixture', 'active_sessions': 1000,
                'violations': [], 'warnings': [], 'daily_execution_approximation': False}
    coverage = {'reference': {'calendar': {'status': 'verified'}, 'historical_universe': {'status': 'verified'}},
                'by_year': [{'year': '2020', 'historical_st_coverage': 1.0, 'turn_coverage': 1.0}]}
    assert evaluate_acceptance(ret, execution=evidence, coverage=coverage)['verdict'] == '有效'


def test_runner_returns_evidence_and_archives_same_verdict(monkeypatch):
    p = panel(n=180, codes=('600001.SH', '600002.SH'))
    p['tradable'], p['quarantined'] = p['close'] > 0, p['close'] < 0
    p['turn'].iloc[:, 1] = 2
    saved = []
    monkeypatch.setattr(bt_runner, '_get_panel', lambda *a, **kw: p)
    monkeypatch.setattr(bt_runner, 'list_strategies', lambda: {'synthetic': {
        'name': '合成', 'category': '验收', 'scorer': 'turn_low', 'factors': ['turn_20d'],
        'rebalance': 40, 'top_pct': 0.5}})
    import backtest.bt_report as report
    monkeypatch.setattr(report, 'archive', lambda *a, **kw: saved.append(kw))
    monkeypatch.setattr(report, 'save_latest', lambda *a, **kw: saved.append(kw))
    result = bt_runner.run_backtest('synthetic', start=p['close'].index[70], end=p['close'].index[-1])
    assert result['execution']['version'] == 'ledger-v2'
    assert result['verdict'] in ('观察', '无效')
    assert all(item['verdict'] == result['verdict'] for item in saved)
    assert result['params']['actual_start'] == p['close'].index[70]


def test_factor_batch_uses_same_execution_ledger(monkeypatch):
    from copy import deepcopy
    from backtest import backtest_all_factors as batch
    from data.config import load_config
    p = panel(n=280, codes=('600001.SH', '600002.SH'))
    records = []
    for date in p['close'].index:
        for code in p['close'].columns:
            record = {field: p[field].loc[date, code] for field in p}
            record.update(date=pd.Timestamp(date), code=code, qtr=pd.Period(date, freq='Q'),
                          mv_q=0, synthetic=1 if code == '600001.SH' else 0)
            records.append(record)
    cfg = deepcopy(load_config('backtest'))
    cfg['factor_batch'].update(min_cross_section=1, min_eligible=1, min_layer=1,
                               min_layer_picks=1, min_picks=1)
    monkeypatch.setattr(batch, 'load_config', lambda *a, **kw: cfg)
    ret = batch.daily_returns(pd.DataFrame(records), 'synthetic')
    assert ret.attrs['execution']['version'] == 'ledger-v2'
    assert ret.attrs['execution']['fills'] == 1
    assert ret.iloc[:60].eq(0).all()  # 不向建仓前日期摊成本。


def test_direction_rejects_missing_open_prices():
    from backtest.bt_engine import BtEngine
    engine = object.__new__(BtEngine)
    with pytest.raises(ValueError, match='必须提供开盘价'):
        engine.backtest_direction(panel()['close'], {})


def test_cache_keeps_unknown_st_nullable_in_both_writer_paths(tmp_path):
    cache = DailyCache(tmp_path / 'synthetic.db')
    record = {'date': '2024-01-02', 'open': 10, 'high': 11, 'low': 9, 'close': 10,
              'is_st': np.nan}
    cache.put_daily('600001.SH', pd.DataFrame([record]))
    cache.put_daily_batch(pd.DataFrame([{**record, 'code': '600002.SH', 'is_st': None}]))
    with cache._conn() as con:
        assert con.execute('SELECT is_st FROM daily_bar ORDER BY code').fetchall() == [(None,), (None,)]


def test_right_stop_executes_next_open_and_includes_overnight_loss():
    p = panel()
    for field in ('close', 'open', 'high', 'low'):
        p[field].iloc[70] = 92
        p[field].iloc[71] = 90
    p['preclose'].iloc[70] = 100
    p['preclose'].iloc[71] = 92
    targets = p['close'] * np.nan
    targets.iloc[60] = 1.0
    roles = p['close'] * 0 + 1
    ret = run(p, cost_per_side=0, target_weights=targets, stop_eligible=roles,
              stop_rules={'hard_stop': 0.07, 'high_drawdown': 0.08},
              signal_dates=[p['close'].index[60]])
    assert ret.iloc[70] == pytest.approx(-0.08)
    assert ret.iloc[71] == pytest.approx(90 / 92 - 1)
    assert ret.iloc[72:].eq(0).all()
    assert (1 + ret).prod() == pytest.approx(0.9)
    assert ret.attrs['execution']['fills'] == 2


def test_right_stop_keeps_limit_down_position_and_retries_next_open():
    p = panel()
    for field in ('close', 'open', 'high', 'low'):
        p[field].iloc[70] = 92
        p[field].iloc[71] = 82.8
        p[field].iloc[72] = 80
    p['preclose'].iloc[70] = 100
    p['preclose'].iloc[71] = 92
    p['preclose'].iloc[72] = 82.8
    targets = p['close'] * np.nan; targets.iloc[60] = 1.0
    ret = run(p, cost_per_side=0, target_weights=targets, stop_eligible=p['close'] * 0 + 1,
              stop_rules={'hard_stop': 0.07, 'high_drawdown': 0.08},
              signal_dates=[p['close'].index[60]])
    assert ret.attrs['execution']['rejected_sells'] == 1
    assert (1 + ret).prod() == pytest.approx(0.8)
    assert ret.iloc[73:].eq(0).all()


def test_classified_strategy_preserves_function_and_uses_shared_ledger(monkeypatch):
    import backtest.bt_engine as engine_module
    p = panel(n=430, codes=('600001.SH', '600002.SH'))
    frames = {code: pd.DataFrame({field: values[code] for field, values in p.items()})
              for code in p['close'].columns}
    monkeypatch.setattr(engine_module, 'classify_series', lambda close, config: pd.Series('right', index=close.index))
    engine = object.__new__(engine_module.BtEngine)
    engine.start, engine.end, engine.topn = p['close'].index[260], p['close'].index[-1], 2
    result = engine.backtest_classified(frames, p['close'], use_mv_pool=False, use_breakout=False)
    assert result['execution']['version'] == 'ledger-v2'
    assert result['execution']['fills'] > 0
    assert result['acceptance']['verdict'] in ('观察', '无效')
    assert len(result['returns']) == len(p['close'].iloc[260:])


def test_legacy_archive_is_downgraded_on_read_without_rewriting(tmp_path):
    from backtest.bt_report import list_archives, load_archive
    target = tmp_path / 'legacy.json'
    payload = {'name': 'legacy', 'verdict': '有效', 'metrics': {'annual_return': 0.1, 'sharpe': 1},
               'returns': [{'date': '2024-01-01', 'ret': 0.001}]}
    target.write_text(json.dumps(payload))
    before = target.read_bytes()
    view = list_archives(tmp_path)['history'][0]
    assert view['verdict'] == '观察'
    assert view['requires_rerun']
    loaded = load_archive(target)
    assert loaded['original_verdict'] == '有效'
    assert loaded['verdict'] == '观察'
    assert target.read_bytes() == before


def test_string_date_metrics_use_monthly_aggregation_and_initial_nav_drawdown():
    from backtest.bt_report import compute_metrics
    dates = pd.bdate_range('2024-01-02', periods=45)
    returns = pd.Series(np.tile([0.01, -0.02], 23)[:45], index=dates)
    as_strings = returns.copy(); as_strings.index = dates.strftime('%Y-%m-%d')
    assert compute_metrics(as_strings)['monthly_win_rate'] == compute_metrics(returns)['monthly_win_rate']
    assert compute_metrics(as_strings)['monthly_win_rate'] != compute_metrics(as_strings)['win_rate']
    loss = pd.Series([-0.1, 0.0], index=dates[:2])
    assert compute_metrics(loss)['max_drawdown'] == pytest.approx(-0.1)


def test_input_fingerprint_changes_with_data_and_is_repeatable():
    from backtest.provenance import build_provenance
    p = panel(n=80)
    first = build_provenance(p, {'name': 'synthetic'})
    assert build_provenance(p, {'name': 'synthetic'})['data_sha256'] == first['data_sha256']
    p['close'].iloc[70] = 99
    changed = build_provenance(p, {'name': 'synthetic'})
    assert changed['data_sha256'] != first['data_sha256']
    assert changed['model_sha256'] == first['model_sha256']
    assert changed['configuration_sha256'] == first['configuration_sha256']


def test_runner_shared_mask_preserves_confirmed_suspension_and_quarantines_bad_ohlc(monkeypatch):
    from backtest import bt_runner as runner
    rows = pd.DataFrame({
        'date': ['2024-01-02', '2024-01-03', '2024-01-04'],
        'open': [10., 0., 11.], 'high': [10., 0., 10.], 'low': [10., 0., 9.],
        'close': [10., 10., 10.], 'preclose': [10., 10., 10.],
        'volume': [100., 0., 100.], 'amount': [1000., 0., 1000.],
        'pct_chg': [0., 0., 0.], 'turn': [1., 0., 1.], 'is_st': [0., 0., 0.]})
    class Cache:
        def __init__(self, read_only):
            assert read_only is True
        def get_daily_batch(self, *args, **kwargs):
            return {'600000.SH': rows}
    monkeypatch.setattr(runner, 'DailyCache', Cache)
    panel = runner._load_prices(['600000.SH'], '2024-01-01', '2024-01-04')
    assert panel['tradable']['600000.SH'].tolist() == [True, False, False]
    assert panel['quarantined']['600000.SH'].tolist() == [False, False, True]
    assert panel['close'].loc['2024-01-03', '600000.SH'] == 10
    assert pd.isna(panel['close'].loc['2024-01-04', '600000.SH'])
