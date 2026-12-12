"""Synthetic-only execution and benchmark regressions (no production writes)."""
import json
from pathlib import Path
import shutil
from types import SimpleNamespace

import pandas as pd
import pytest
import yaml

from data.cache import DailyCache
from data.config import BASE, load_config
from validation.execution_review import (
    artifact_status, build, candidate_codes, replay, summarize,
    settings,
)


def quotes():
    days = pd.bdate_range('2023-01-02', '2023-11-30').strftime('%Y-%m-%d').tolist()
    return days, pd.DataFrame({'date': days, 'open': 10., 'high': 11., 'low': 8.,
                               'close': 10., 'preclose': 10., 'volume': 100., 'is_st': 0.})


def run(frame, days, day='2023-08-25', horizon=1, retry=3):
    return replay(frame, days, day, '600001.SH', horizon, retry_sessions=retry, min_history=60)


@pytest.mark.parametrize('signal,tax', [('2023-08-17', .001), ('2023-08-25', .0005)])
def test_open_to_open_costs_and_dated_tax(signal, tax):
    days, frame = quotes()
    pos = days.index(signal)
    frame.loc[pos + 1, 'open'] = 10.1
    frame.loc[pos + 2, 'open'] = 10.4
    # Close observations differ from executable opens; they must not define the return.
    frame.loc[pos + 1:pos + 2, 'close'] = 10.7
    result = run(frame, days, day=signal)
    cfg = load_config('backtest')['execution']
    cost = cfg['commission_per_side'] + cfg['slippage_per_side']
    expected = (10.4 / 10.1) / (1 + cost) * (1 - cost - tax) - 1
    assert result['status'] == 'completed'
    assert result['net_return'] == pytest.approx(expected)
    assert result['entry_date'] == days[pos + 1]
    assert result['exit_date'] == days[pos + 2]
    assert result['holding_sessions'] == 1
    assert result['execution']['fills'] == 2


def test_refused_entry_is_cash_decision_not_removed_sample():
    days, frame = quotes()
    pos = days.index('2023-08-25')
    frame.loc[pos + 1, 'open'] = 11.
    result = run(frame, days)
    assert result['status'] == 'entry_rejected'
    assert result['net_return'] == 0
    assert result['execution']['rejected_buys'] == 1
    assert result['execution']['fills'] == 0


@pytest.mark.parametrize('flag', [float('nan'), 2])
def test_unknown_or_invalid_st_during_execution_is_unverified(flag):
    days, frame = quotes()
    pos = days.index('2023-08-25')
    frame.loc[pos + 1, 'is_st'] = flag
    result = run(frame, days)
    assert result['status'] == 'unverified_st_metadata'
    assert result['net_return'] is None
    assert result['unverified_st_sessions'] == 1


def test_st_gap_after_actual_exit_does_not_invalidate_closed_trade():
    days, frame = quotes()
    pos = days.index('2023-08-25')
    frame.loc[pos + 3:, 'is_st'] = float('nan')
    result = run(frame, days)
    assert result['status'] == 'completed'
    assert result['unverified_st_sessions'] == 0


def test_exit_refusal_retries_after_price_rebounds():
    days, frame = quotes()
    pos = days.index('2023-08-25')
    frame.loc[pos + 2, 'open'] = 9.
    frame.loc[pos + 3, 'open'] = 9.2
    result = run(frame, days)
    assert result['status'] == 'completed'
    assert result['exit_date'] == days[pos + 3]
    assert result['holding_sessions'] == 2
    assert result['exit_delayed_sessions'] == 1
    assert result['execution']['rejected_sells'] == 1
    assert result['net_return'] < -.08


def test_retry_budget_never_reports_unliquidated_position_as_completed_return():
    days, frame = quotes()
    pos = days.index('2023-08-25')
    frame.loc[pos + 2:pos + 4, 'open'] = 9.
    result = run(frame, days, retry=2)
    assert result['status'] == 'exit_pending'
    assert result['net_return'] is None
    assert result['execution']['rejected_sells'] == 3


def test_missing_held_quote_is_explicit_and_future_outcomes_do_not_enter_replay():
    days, frame = quotes()
    pos = days.index('2023-08-25')
    frame.loc[pos + 2, 'close'] = float('nan')
    result = run(frame, days, horizon=5)
    assert result['status'] == 'unverified_valuation'
    assert result['net_return'] is None
    assert result['execution']['missing_valuation_sessions'] == 1
    frame.loc[pos + 20:, 'open'] = 900
    changed_future = run(frame, days, horizon=5)
    assert changed_future == result


def test_unmatured_horizon_keeps_pending_and_never_sells_on_entry_day():
    days, frame = quotes()
    pos = days.index('2023-08-25')
    result = run(frame, days[:pos + 2], horizon=1)
    assert result['status'] == 'exit_not_due'
    assert result['net_return'] is None
    assert result['execution']['fills'] == 1


def workspace(tmp_path):
    config = tmp_path / 'config'
    config.mkdir()
    for name in ('execution_review', 'backtest'):
        shutil.copy(BASE / 'config' / f'{name}.yaml.example', config / f'{name}.yaml.example')
    cfg = load_config('execution_review', config_dir=config)
    cfg['horizons_sessions'] = [1]
    cfg['benchmark'].update(paired_samples_per_date=2, history_samples_per_date=1,
                             history_start='2023-01-01', history_end='2023-03-31', history_frequency='ME')
    cfg['runtime'].update(max_jobs_per_run=1, checkpoint_every=1)
    (config / 'execution_review.yaml').write_text(yaml.safe_dump(cfg), encoding='utf-8')
    cache_dir = tmp_path / 'data/cache'
    cache = DailyCache(cache_dir / 'bars.db')
    days = pd.bdate_range('2022-01-03', '2023-11-30').strftime('%Y-%m-%d').tolist()
    frame = pd.DataFrame({'date': days, 'open': 10., 'high': 11., 'low': 8.,
                          'close': 10., 'preclose': 10., 'volume': 100., 'is_st': 0.})
    for code in ('600001.SH', '600002.SH', '600003.SH'):
        cache.put_daily(code, frame)
    ref = cache_dir / 'reference'
    ref.mkdir()
    (ref / 'trade_calendar.json').write_text(json.dumps({
        'status': 'success', 'independent_of_prices': True, 'sessions': days,
        'end_date': days[-1], 'markets': ['SH', 'SZ'], 'source': 'synthetic'}))
    logs = tmp_path / 'logs'
    logs.mkdir()
    pool = logs / 'pitch_track_pool_synthetic.json'
    pool.write_text(json.dumps({'entries': [{'code': '600001.SH', 'entry_date': '2023-10-13',
                                           'otype': 'synthetic'}]}))
    return cache, frame, pool


def test_signal_day_sampling_excludes_unknown_st_and_future_listing(tmp_path):
    cache, frame, _ = workspace(tmp_path)
    unknown = frame.copy()
    unknown['is_st'] = float('nan')
    cache.put_daily('600004.SH', unknown)
    cache.put_daily('600005.SH', frame[frame.date >= '2023-02-01'])
    selected, count = candidate_codes(DailyCache(cache.db_path, read_only=True), '2023-01-31',
                                      '2022-01-01', 60, 'qfq', 'synthetic', 50)
    assert count == 3
    assert set(selected) == {'600001.SH', '600002.SH', '600003.SH'}
    again, _ = candidate_codes(cache, '2023-01-31', '2022-01-01', 60, 'qfq', 'synthetic', 50)
    assert selected == again


def test_historical_cutoff_excludes_future_signals_and_their_market_queries(tmp_path, monkeypatch):
    _, _, pool = workspace(tmp_path)
    payload = json.loads(pool.read_text())
    future = {'code': '600002.SH', 'entry_date': '2023-10-16', 'otype': 'future'}
    payload['entries'].extend([future, future.copy()])
    pool.write_text(json.dumps(payload))
    import validation.execution_review as module
    original = module.candidate_codes
    queried_dates = []

    def bounded_query(cache, signal_date, *args, **kwargs):
        queried_dates.append(signal_date)
        return original(cache, signal_date, *args, **kwargs)

    monkeypatch.setattr(module, 'candidate_codes', bounded_query)
    artifact = build(tmp_path, as_of='2023-10-13')
    checkpoint = json.loads((tmp_path / 'output/execution_review/checkpoint.json').read_text())
    assert artifact['excluded_future_signals'] == 1
    assert all(job['signal_date'] <= '2023-10-13' for job in checkpoint['jobs'])
    assert queried_dates and max(queried_dates) <= '2023-10-13'


@pytest.mark.parametrize('key,value', [('runtime.budget_seconds', float('inf')),
    ('runtime.budget_seconds', float('nan')), ('runtime.max_jobs_per_run', 1.5),
    ('runtime.checkpoint_every', True), ('runtime.api_sample_limit', 0),
    ('max_exit_retry_sessions', 1.5), ('benchmark.paired_samples_per_date', 0),
    ('horizons_sessions', [1, 1])])
def test_invalid_budgets_and_duplicate_horizons_cannot_start_work(tmp_path, key, value):
    workspace(tmp_path)
    path = tmp_path / 'config/execution_review.yaml'
    cfg = yaml.safe_load(path.read_text())
    parent = cfg
    parts = key.split('.')
    for part in parts[:-1]: parent = parent[part]
    parent[parts[-1]] = value
    path.write_text(yaml.safe_dump(cfg))
    with pytest.raises(ValueError):
        settings(tmp_path)


def test_bounded_resume_generates_real_panels_once_and_invalidation_is_explicit(tmp_path, monkeypatch):
    cache, _, pool = workspace(tmp_path)
    import validation.execution_review as module
    original = module.replay
    calls = []

    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(module, 'replay', counted)
    first = build(tmp_path, as_of='2023-11-30')
    assert first['status'] == 'partial'
    assert first['progress']['done'] == len(calls) == 1
    for _ in range(first['progress']['total']):
        last = build(tmp_path, as_of='2023-11-30')
        if last['status'] == 'complete':
            break
    assert last['progress']['done'] == len(calls) == last['progress']['total']
    assert last['rows'][0]['comparable']
    assert last['rows'][0]['excess_mean_pct'] == pytest.approx(0)
    assert not last['rows'][0]['type_winrate_comparable']
    assert last['historical_rows'][0]['n_completed'] == 3
    assert artifact_status(tmp_path, pool)['available']
    before = len(calls)
    build(tmp_path, as_of='2023-11-30')
    assert len(calls) == before  # Completed checkpoint doesn't execute again.
    calendar_path = tmp_path / 'data/cache/reference/trade_calendar.json'
    original_calendar = calendar_path.read_text()
    calendar = json.loads(original_calendar)
    calendar['source'] = 'synthetic correction'
    calendar_path.write_text(json.dumps(calendar))
    assert artifact_status(tmp_path, pool)['reason'] == 'calendar_changed'
    calendar_path.write_text(original_calendar)
    (tmp_path / 'config/backtest.yaml').write_text('execution:\n  slippage_per_side: 0.002\n')
    stale = artifact_status(tmp_path, pool)
    assert stale['status'] == 'stale'
    assert stale['reason'] == 'model_or_config_changed'


def test_input_changes_while_building_cannot_publish_available_benchmark(tmp_path, monkeypatch):
    cache, _, pool = workspace(tmp_path)
    import validation.execution_review as module
    original = module.replay

    def mutate_after_read(*args, **kwargs):
        result = original(*args, **kwargs)
        with cache._conn() as conn:
            conn.execute("UPDATE daily_bar SET volume=volume+1 WHERE code='600001.SH' AND date='2023-01-03'")
        return result

    monkeypatch.setattr(module, 'replay', mutate_after_read)
    artifact = build(tmp_path, as_of='2023-11-30')
    assert artifact['status'] == 'input_changed'
    assert not artifact['available']
    assert artifact_status(tmp_path, pool)['status'] == 'stale'


def test_api_exposes_execution_contract_without_creating_type_downgrades(tmp_path):
    _, _, _ = workspace(tmp_path)
    for _ in range(8):
        artifact = build(tmp_path, as_of='2023-11-30')
        if artifact['status'] == 'complete':
            break
    from deck.services.research import live_validation
    api = SimpleNamespace(BASE=tmp_path, _validation_cache={'data': None, 'ts': 0},
        _read_path=lambda path: json.loads(path.read_text()),
        _record_failure=lambda *args: pytest.fail(str(args)),
        _batch_review_payload=lambda _: {}, _verdict_history=lambda: [])
    payload = live_validation(api)
    assert payload['execution_review']['available']
    assert payload['execution_review']['rows'][0]['comparable']
    assert payload['execution_review']['rows'][0]['actual_net_mean_pct'] < 0
    assert not payload['rows'] and not payload['rows_t5']  # No fabricated close observations.
    assert not payload['diagnosis'].get('down_warn')


def test_pending_benchmark_cannot_be_silently_dropped_from_comparison():
    common = {'signal_date': '2023-10-13', 'horizon_sessions': 1, 'execution': {}}
    state = {'status': 'complete', 'updated_at': 'synthetic', 'fingerprint': 'synthetic',
             'cost_model': {}, 'as_of': '2023-11-30', 'pool_sha256': 'pool', 'calendar_sha256': 'calendar',
             'database_version': [], 'jobs': [1, 2, 3],
             'config': {'horizons_sessions': [1], 'return_basis': 'next_open_to_exit_open_net_cash',
                        'holding_definition': 'synthetic', 'exit_policy': 'synthetic',
                        'max_exit_retry_sessions': 2, 'runtime': {'api_sample_limit': 5}},
             'cohorts': {'2023-10-13': {'paired_market': 2}},
             'results': {'1': {**common, 'kind': 'actual', 'otype': 'synthetic', 'net_return': .02, 'status': 'completed'},
                         '2': {**common, 'kind': 'paired_market', 'net_return': .01, 'status': 'completed'},
                         '3': {**common, 'kind': 'paired_market', 'net_return': None, 'status': 'exit_pending'}}}
    row = summarize(state)['rows'][0]
    assert not row['comparable']
    assert row['excess_mean_pct'] is None
    assert row['paired_market']['n_pending'] == 1
