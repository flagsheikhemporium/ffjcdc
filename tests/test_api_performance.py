# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Use synthetic responses only; no HTTP server, market source or real DB."""
import copy
import io
import json
import time

import pytest

from scripts import profile_decision_api as profile


@pytest.fixture
def cfg():
    return {'base_url': 'http://127.0.0.1:8787',
            'targets': [{'name': 'gate', 'path': '/api/decision_context'}],
            'concurrency': [1, 4], 'samples_per_level': 4, 'warmup_requests': 0,
            'request_timeout_seconds': 1, 'total_budget_seconds': 5,
            'maximum_response_bytes': 10000, 'output_dir': 'output/performance',
            'acceptance': {'max_error_rate': 0.0, 'max_p95_ms': 1000}}


def success(*_):
    return {'sent': True, 'status': 200, 'error': None, 'bytes': 100, 'elapsed_ms': 10,
            'server_total_ms': 8, 'server_stages_ms': {'data_freshness': 7}}


@pytest.mark.parametrize('change', [
    {'base_url': 'https://example.com'},
    {'base_url': 'http://secret:token@127.0.0.1:8787'},
    {'base_url': 'http://127.0.0.1:8787/api/update'},
    {'targets': [{'name': 'unsafe', 'path': '/api/export'}]},
    {'targets': [{'name': 'unsafe', 'path': '/api/decide'}]},
    {'concurrency': [1, 17]}, {'concurrency': [True]}, {'concurrency': [[1]]},
    {'samples_per_level': 1001}, {'total_budget_seconds': float('inf')},
    {'output_dir': '../outside'},
])
def test_only_bounded_local_read_targets_are_accepted(cfg, change):
    cfg.update(change)
    with pytest.raises(ValueError):
        profile.settings(cfg)


def test_percentile_and_complete_concurrent_report(cfg):
    assert profile.percentile([1, 2, 3, 4], .95) == pytest.approx(3.85)
    report = profile.benchmark(cfg, 'synthetic', fetch=success)
    assert report['accepted']
    assert [row['sent'] for row in report['rounds']] == [4, 4]
    assert all(row['end_to_end']['p95_ms'] == 10 for row in report['rounds'])
    assert all(row['largest_stage_p50'] == 'data_freshness' for row in report['rounds'])
    assert len(report['configuration_sha256']) == 64


def test_error_and_exhausted_budget_cannot_pass(cfg):
    def failure(*_):
        return {**success(), 'error': 'TimeoutError'}
    report = profile.benchmark(cfg, 'synthetic_error', fetch=failure)
    assert not report['accepted']
    assert all(row['error_rate'] == 1 for row in report['rounds'])
    row = profile.measure(cfg['targets'][0], 1, cfg, time.monotonic() - 1, success)
    assert not row['complete'] and not row['accepted'] and row['sent'] == 0


def test_initial_request_failure_is_preserved_in_acceptance(cfg):
    calls = 0
    def first_failure(*args):
        nonlocal calls
        calls += 1
        return {**success(), 'error': 'TimeoutError'} if calls == 1 else success()
    report = profile.benchmark(cfg, 'first_error', fetch=first_failure)
    assert all(row['accepted'] for row in report['rounds'])
    assert not report['accepted']


def test_http_sample_retains_only_valid_known_timings(cfg, monkeypatch):
    payload = {'ok': True, 'allow_buy': False, 'candidates': ['private-data'],
               'performance': {'total_ms': 12,
                  'stages_ms': {'data_freshness': 11, 'risk_policy': float('nan'),
                                'candidate_risk': True, 'private-data': 1}}}
    class Response(io.BytesIO):
        status = 200
    class Opener:
        def open(self, request, timeout):
            assert request.method == 'GET'
            assert request.full_url == cfg['base_url'] + '/api/decision_context'
            return Response(json.dumps(payload).encode())
    monkeypatch.setattr(profile, 'build_opener', lambda *handlers: Opener())
    result = profile.sample(cfg['base_url'], '/api/decision_context', cfg, time.monotonic() + 1)
    assert not result['error']
    assert result['server_stages_ms'] == {'data_freshness': 11}
    assert 'private-data' not in json.dumps(result)
    assert profile.NoRedirect().redirect_request(None, None, 302, '', {}, '/api/update') is None


def test_response_contract_and_size_fail_closed(cfg, monkeypatch):
    class Response(io.BytesIO):
        status = 200
    class Opener:
        def open(self, *args, **kwargs):
            return Response(b'{"ok":true}')
    monkeypatch.setattr(profile, 'build_opener', lambda *handlers: Opener())
    assert profile.sample(cfg['base_url'], '/api/decision_context', cfg, time.monotonic()+1)['error']
    tiny = copy.deepcopy(cfg)
    tiny['maximum_response_bytes'] = 2
    assert profile.sample(cfg['base_url'], '/api/decision_context', tiny, time.monotonic()+1)['error']
