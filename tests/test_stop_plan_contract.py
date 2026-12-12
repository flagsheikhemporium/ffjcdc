# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Stop contracts use synthetic market rows and temporary state only."""
import copy
import json
import shutil
import sqlite3
from pathlib import Path

import pandas as pd
import pytest
import yaml

import data.config as config_module
from risk import position_stop_check as positions
from risk import stop_monitor as monitor
from risk import type_stop_rules as rules
from strategy import portfolio


def bars(last=93, *, count=20):
    dates = pd.bdate_range('2026-10-01', periods=count)
    frame = pd.DataFrame({'date': dates.strftime('%Y-%m-%d'), 'open': [100.] * count,
                         'high': [101.] * count, 'low': [99.] * count,
                         'close': [100.] * count, 'volume': [1000.] * count})
    return pd.concat([frame, pd.DataFrame([
        {'date': '2026-11-02', 'open': last, 'high': last + 1, 'low': last - 1,
         'close': last, 'volume': 1000}])], ignore_index=True)


def position(**changes):
    row = {'code': 'SYNTH.SH', 'otype': 'reversal', 'score': 75,
           'entry_date': '2026-11-02', 'entry_price': 100, 'status': 'holding'}
    row.update(changes)
    return row


def atr_plan():
    return {'otype': 'reversal', 'atr_period': 14, 'atr_basis': 'before_entry',
            'atr_stop_mult': 3, 'logic_fail_rules': [], 'rule_version': 'approved-v1'}


def test_rules_are_dynamic_and_defensive_nulls_and_existing_thresholds_survive(tmp_path, monkeypatch):
    template = config_module.CONFIG_DIR / 'portfolio.yaml.example'
    shutil.copy(template, tmp_path / template.name)
    monkeypatch.setattr(config_module, 'CONFIG_DIR', tmp_path)
    original = rules.type_stop_plan('breakout', 80)
    assert original['stop_loss_pct'] == .10 and original['max_drawdown_pct'] == .12
    assert original['time_stop_weeks'] == 4
    assert rules.type_stop_plan('breakout', 64)['max_drawdown_pct'] == .09
    assert rules.type_stop_plan('reversal')['atr_stop_mult'] == 3
    for kind in ('quality_gap', 'pv_consensus'):
        assert rules.type_stop_plan(kind)['stop_loss_pct'] is None
        assert rules.type_stop_plan(kind)['max_drawdown_pct'] is None
    (tmp_path / 'portfolio.yaml').write_text(yaml.safe_dump({
        'stop_rules': {'types': {'breakout': {'stop_loss_pct': .13}}}}))
    changed = rules.type_stop_plan('breakout', 80)
    assert changed['stop_loss_pct'] == .13 and changed['rule_fingerprint'] != original['rule_fingerprint']
    assert portfolio.stop_plan_for('breakout', score=80) == changed


def test_persisted_plan_wins_and_never_inherits_new_triggers():
    snapshot = {'otype': 'breakout', 'stop_loss_pct': .2, 'source': 'approved-source',
                'rule_version': 'approved-v1'}
    pos = position(otype='breakout', score=99, stop_plan=snapshot)
    selected = rules.resolve_stop_plan(pos)
    assert selected['stop_loss_pct'] == .2 and selected['rule_version'] == 'approved-v1'
    assert selected['source'] == 'approved-source' and 'time_stop_weeks' not in selected
    selected['stop_loss_pct'] = .9
    assert pos['stop_plan']['stop_loss_pct'] == .2
    assert portfolio.stop_plan_for('breakout', existing=snapshot)['stop_loss_pct'] == .2


def test_atr_stop_uses_real_pre_entry_true_range_and_original_multiplier():
    frame = bars()
    result = rules.evaluate_stop_plan(position(), atr_plan(), frame, '2026-11-02')
    check = next(row for row in result['checks'] if row['rule'] == 'ATR止损')
    assert check['atr'] == 2 and check['stop_line'] == 94 and check['status'] == 'triggered'
    # The wide entry-day gap does not contaminate the already-known ATR baseline.
    assert result['metrics']['atr'] == 2


@pytest.mark.parametrize('missing', ['history', 'high', 'entry_date'])
def test_atr_missing_evidence_is_unavailable_and_cannot_signal_a_sale(missing):
    frame = bars(count=5 if missing == 'history' else 20)
    pos = position()
    if missing == 'high':
        frame.loc[0:19, 'high'] = None
    if missing == 'entry_date':
        pos['entry_date'] = None
    result = rules.evaluate_stop_plan(pos, atr_plan(), frame, '2026-11-02')
    assert next(c for c in result['checks'] if c['rule'] == 'ATR止损')['status'] == 'unavailable'
    assert not any(s['level'] == 'SELL' for s in result['signals'])


def test_missing_fill_is_not_inferred_and_overdue_time_rule_does_not_crash():
    plan = {'stop_loss_pct': .1, 'time_stop_weeks': 1, 'time_stop_min_gain': 0,
            'max_drawdown_pct': .1, 'atr_stop_mult': 3, 'atr_period': 14, 'atr_basis': 'before_entry',
            'trailing_ma': 3, 'logic_fail_rules': [{'name': '动量再转负', 'detector': 'momentum_negative',
                                                  'period': 20, 'threshold': 0.0}]}
    pos = position(entry_price=None, entry_date='2026-01-01')
    result = rules.evaluate_stop_plan(pos, plan, bars(last=10), '2026-11-02')
    assert result['metrics']['entry_price'] is None and result['metrics']['drawdown'] is None
    assert result['status'] == 'unavailable' and not any(s['level'] == 'SELL' for s in result['signals'])
    assert positions._fill_entry_price(pos, bars()) is None


def test_trailing_stop_requires_post_entry_samples_and_future_rows_are_excluded():
    plan = {'trailing_ma': 10, 'logic_fail_rules': []}
    frame = bars()
    frame.loc[len(frame)] = ['2026-11-03', 1, 2, .5, 1, 1000]
    result = rules.evaluate_stop_plan(position(), plan, frame, '2026-11-02')
    assert result['metrics']['cur_price'] == 93 and result['metrics']['data_date'] == '2026-11-02'
    assert next(c for c in result['checks'] if c['rule'] == '移动止损')['status'] == 'unavailable'
    assert not any(s['level'] == 'SELL' for s in result['signals'])


def test_both_monitors_honor_the_same_position_snapshot(monkeypatch):
    snapshot = {'otype': 'breakout', 'stop_loss_pct': .2, 'rule_version': 'approved-v1'}
    pos = position(otype='breakout', stop_plan=snapshot, monitor_source='portfolio')
    monkeypatch.setattr(positions, '_latest_bars', lambda *args: bars())
    monkeypatch.setattr(monitor, '_single_series', lambda *args: bars())
    one = positions.check_position(pos, '2026-11-02')
    two = monitor._check_one(pos, rules.type_stop_plan('breakout'), ref_date='2026-11-02')
    assert one['plan'] == two['plan']
    assert one['plan']['stop_loss_pct'] == .2
    assert not any(s['level'] == 'SELL' for s in one['signals'] + two['alerts'])


def test_pool_monitor_actually_merges_holdings_with_holding_plan_priority(tmp_path, monkeypatch):
    log = tmp_path / 'logs'
    log.mkdir()
    (log / 'pitch_track_pool_1.json').write_text(json.dumps({'entries': [
        {'code': 'SYNTH.SH', 'entry_close': 100, 'entry_date': '2026-11-02', 'otype': 'breakout'}]}))
    monkeypatch.setattr(monitor, 'BASE', tmp_path)
    holding = position(otype='breakout', stop_plan={'stop_loss_pct': .2, 'rule_version': 'holding-v1'})
    monkeypatch.setattr(portfolio, '_load', lambda: {'positions': [holding]})
    monkeypatch.setattr(monitor, '_single_series', lambda *args: bars())
    result = json.loads(monitor.run().read_text())
    assert result['monitored'] == 1
    assert result['entries'][0]['monitor_source'] == 'portfolio'
    assert result['entries'][0]['plan']['rule_version'] == 'holding-v1'
    assert result['triggered'] == 0


def test_sync_preserves_approved_rule_snapshot_instead_of_re_resolving(tmp_path, monkeypatch):
    log = tmp_path / 'logs'
    log.mkdir()
    from datetime import datetime
    snapshot = {'otype': 'breakout', 'stop_loss_pct': .2, 'rule_version': 'approved-v1', 'source': 'approval'}
    records = [{'decision_id': 'synthetic-1', 'code': 'SYNTH.SH', 'action': 'buy',
                'date': datetime.now().date().isoformat(), 'ts': datetime.now().isoformat(),
                'otype': 'breakout', 'score': 99, 'stop_plan': snapshot}]
    path = log / 'deck_decisions.json'
    path.write_text(json.dumps(records))
    monkeypatch.setattr(portfolio, 'BASE', tmp_path)
    monkeypatch.setattr(portfolio, 'DECISIONS_JSON', path)
    monkeypatch.setattr(portfolio, 'PORTFOLIO_JSON', log / 'portfolio.json')
    monkeypatch.setattr(portfolio, '_risk_map', lambda: {})
    monkeypatch.setattr(portfolio, '_industry_of', lambda *args: '')
    monkeypatch.setattr(portfolio, '_risk_gate', lambda *args: (True, 'synthetic'))
    monkeypatch.setattr(portfolio, '_entry_price_of', lambda *args: (100, 'synthetic'))
    monkeypatch.setattr(portfolio, '_name_of', lambda *args: 'Synthetic')
    assert portfolio.sync_from_decisions()['added'] == ['SYNTH.SH']
    selected = portfolio._load()['positions'][0]['stop_plan']
    assert selected['stop_loss_pct'] == .2 and selected['source'] == 'approval'
    assert selected['rule_version'] == 'approved-v1'


@pytest.mark.parametrize('module,function', [(positions, '_latest_bars'), (monitor, '_single_series')])
def test_quote_readers_are_readonly_and_observe_committed_wal(tmp_path, monkeypatch, module, function):
    path = tmp_path / 'bars.db'
    monkeypatch.setattr(module, 'BARS_DB', str(path))
    read = getattr(module, function)
    with pytest.raises(sqlite3.OperationalError):
        read('SYNTH.SH')
    assert not path.exists()
    con = sqlite3.connect(path)
    try:
        con.execute('PRAGMA journal_mode=WAL')
        con.execute('CREATE TABLE daily_bar(code,date,adjust,open,high,low,close,volume)')
        con.execute("INSERT INTO daily_bar VALUES ('SYNTH.SH','2026-11-02','qfq',100,101,99,100,1000)")
        con.commit()
        assert read('SYNTH.SH').iloc[-1]['close'] == 100
    finally:
        con.close()


def test_future_financial_disclosure_cannot_trigger_a_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(rules, 'resolve_cache_dir', lambda: tmp_path)
    with sqlite3.connect(tmp_path / 'finance_ts.db') as con:
        con.execute('CREATE TABLE financials_ts(code,ann_date,n_income,total_hldr_eqy_exc_min_int)')
        con.executemany('INSERT INTO financials_ts VALUES (?,?,?,?)', [
            ('SYNTH.SH','2026-10-01',10,100), ('SYNTH.SH','2026-11-03',-100,100)])
    assert rules.latest_roe('SYNTH.SH', '2026-11-02')['roe'] == .1


def test_invalid_plan_is_explicit_instead_of_silent_numeric_fallback():
    with pytest.raises(ValueError, match='stop_loss_pct'):
        rules.resolve_stop_plan(position(stop_plan={'stop_loss_pct': float('nan')}))
