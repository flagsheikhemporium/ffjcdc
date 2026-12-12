# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""研究API期限与收益口径隔离；只读取临时合成JSON。"""
import json
import os
from types import SimpleNamespace

import pytest

from deck.services.research import live_validation


ACTUAL_BASIS = 'entry_close_to_horizon_close'


def write_json(path, payload):
    path.write_text(json.dumps(payload), encoding='utf-8')


def validation_api(tmp_path, *, t1=-.01, t5=-.03):
    logs = tmp_path / 'logs'
    logs.mkdir()
    write_json(logs / 'pitch_track_pool_synthetic.json', {'entries': [
        {'code': f'synthetic-{i}', 'otype': 'synthetic', 'score': 80,
         'entry_date': '2024-01-02', 'fwd': {'t1': {'ret': t1}, 't5': {'ret': t5}}}
        for i in range(20)]})
    failures = []
    api = SimpleNamespace(
        BASE=tmp_path, _validation_cache={'data': None, 'ts': 0},
        _read_path=lambda path: json.loads(path.read_text(encoding='utf-8')),
        _record_failure=lambda service, error: failures.append((service, str(error))),
        _batch_review_payload=lambda _: {}, _verdict_history=lambda: [])
    api.failures = failures
    return api, logs / 'opportunity_winrates_full_2011_2026.json'


def monthly_benchmark():
    return {'date': '2024-01-01', 'meta': {'horizons_months': [1, 3, 6]},
            'results': {'synthetic': {'1': {'n': 100, 'avg_ret': .1, 'winrate': .8}}}}


def daily_benchmark(basis=ACTUAL_BASIS):
    return {'date': '2024-01-01', 'meta': {'horizons_sessions': [1, 5], 'return_basis': basis},
            'results': {'synthetic': {'1': {'n': 100, 'avg_ret': .02, 'winrate': .8},
                                      '5': {'n': 80, 'avg_ret': .01, 'winrate': .7}}}}


def test_monthly_benchmark_cannot_downgrade_daily_observations(tmp_path):
    api, source = validation_api(tmp_path)
    write_json(source, monthly_benchmark())
    result = live_validation(api)
    for row in result['rows'] + result['rows_t5'] + result['diagnosis']['by_type']:
        assert not row['comparable']
        assert row['comparison_status'] == 'horizon_mismatch'
        assert row['bench_avg'] is row['bench_win'] is row['diff'] is None
        assert '不据此降权' in row['comparison_note']
    diagnosis = result['diagnosis']['by_type'][0]
    assert diagnosis['n'] == 20 and diagnosis['avg'] == -.01
    assert diagnosis['action'] == '观察'
    assert diagnosis['verdict'] == '不可比'
    assert not result['diagnosis'].get('down_warn')
    assert result['benchmark_evidence']['horizons_months'] == [1, 3, 6]
    assert api.failures == []


def test_same_horizon_same_return_basis_compares_independently(tmp_path):
    api, source = validation_api(tmp_path, t5=.03)
    write_json(source, daily_benchmark())
    result = live_validation(api)
    t1, t5 = result['rows'][0], result['rows_t5'][0]
    assert t1['comparable'] and t1['horizon_sessions'] == 1
    assert t1['diff'] == pytest.approx(-.03)
    assert t5['comparable'] and t5['horizon_sessions'] == 5
    assert t5['diff'] == pytest.approx(.02)
    diagnosis = result['diagnosis']['by_type'][0]
    assert diagnosis['action'] == '降权提示'
    assert diagnosis['verdict'] == '低于预期'
    assert diagnosis['t5_avg'] == .03
    assert result['review']['recovered'] == result['review']['confirmed'] == []
    assert result['diagnosis']['down_warn'][0]['reason'] == '低于同期限同口径基准'
    assert api.failures == []


@pytest.mark.parametrize('basis', [None, 'next_open_to_horizon_close'])
def test_matching_sessions_without_matching_return_basis_remains_observation(tmp_path, basis):
    api, source = validation_api(tmp_path)
    write_json(source, daily_benchmark(basis))
    result = live_validation(api)
    diagnosis = result['diagnosis']['by_type'][0]
    assert diagnosis['comparison_status'] == 'return_basis_mismatch'
    assert diagnosis['diff'] is None and diagnosis['bench_avg'] is None
    assert diagnosis['action'] == '观察'
    assert not result['diagnosis'].get('down_warn')


def test_per_item_explicit_session_metadata_can_supply_matching_evidence(tmp_path):
    api, source = validation_api(tmp_path)
    write_json(source, {'results': {'synthetic': {'daily_fixture': {
        'horizon_sessions': 1, 'return_basis': ACTUAL_BASIS,
        'n': 100, 'avg_ret': .02, 'winrate': .8}}}})
    result = live_validation(api)
    assert result['rows'][0]['comparable']
    assert result['rows'][0]['diff'] == pytest.approx(-.03)
    assert not result['rows_t5'][0]['comparable']


def test_benchmark_change_invalidates_cache_without_pool_change(tmp_path):
    api, source = validation_api(tmp_path)
    write_json(source, monthly_benchmark())
    first = live_validation(api)
    old_stat = source.stat()
    write_json(source, daily_benchmark())
    os.utime(source, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 1_000_000_000))
    second = live_validation(api)
    assert first is not second
    assert not first['rows'][0]['comparable']
    assert second['rows'][0]['comparable']
    assert second['diagnosis']['by_type'][0]['action'] == '降权提示'


def test_non_finite_actual_or_empty_benchmark_is_never_zero_evidence(tmp_path):
    api, source = validation_api(tmp_path, t1=float('nan'))
    empty = daily_benchmark()
    empty['results']['synthetic']['5']['n'] = 0
    write_json(source, empty)
    result = live_validation(api)
    assert result['rows'] == []
    assert result['diagnosis']['by_type'] == []
    assert result['rows_t5'][0]['comparison_status'] == 'insufficient_benchmark'
    assert result['rows_t5'][0]['diff'] is None
    assert api.failures == []
