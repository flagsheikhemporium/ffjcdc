"""Manual starts serialize and never preempt an automatic writer."""
import json
from types import SimpleNamespace

import pytest

from data import manual_update as mu
from data.pipeline_runtime import atomic_json, process_lock


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(mu, 'BASE', tmp_path)
    monkeypatch.setattr(mu, 'LOGS', tmp_path / 'logs')
    monkeypatch.setattr(mu, '_pid_alive', lambda pid, ts=None: bool(pid))
    return tmp_path


def test_active_pipeline_is_rejected_without_spawning(isolated, monkeypatch):
    monkeypatch.setattr(mu.subprocess, 'Popen', lambda *a, **k: pytest.fail('must not spawn'))
    with process_lock(isolated / 'data/logs/daily_pipeline.lock'):
        assert mu.check_busy()[0]
        assert mu.start()['ok'] is False
    assert not mu.check_busy()[0]


def test_launch_is_immediately_visible_and_second_start_is_refused(isolated, monkeypatch):
    calls = []
    def spawn(*args, **kwargs):
        calls.append(args)
        return SimpleNamespace(pid=12345)
    monkeypatch.setattr(mu.subprocess, 'Popen', spawn)
    result = mu.start()
    assert result['ok']
    assert mu.status()['busy']
    assert not mu.start()['ok']
    assert len(calls) == 1


def test_concurrent_start_guard_is_stable(isolated, monkeypatch):
    monkeypatch.setattr(mu.subprocess, 'Popen', lambda *a, **k: pytest.fail('must not spawn'))
    with process_lock(mu.LOGS / 'manual_update_start.lock'):
        assert not mu.start()['ok']


def test_failed_spawn_does_not_leave_five_minute_busy_marker(isolated, monkeypatch):
    def fail(*a, **k):
        raise OSError('synthetic spawn failure')
    monkeypatch.setattr(mu.subprocess, 'Popen', fail)
    assert not mu.start()['ok']
    assert not mu.check_busy()[0]
    assert mu.status()['last']['status'] == 'failed'


def test_completion_wins_over_late_launch_acknowledgement(isolated):
    ts = '20261103_130000_000001'
    atomic_json(mu.LOGS / f'manual_update_{ts}_done.json',
                {'ts': ts, 'status': 'done', 'pid': 123, 'finished_at': 'now'})
    atomic_json(mu.LOGS / f'manual_update_{ts}_launch.json',
                {'ts': ts, 'status': 'running', 'pid': 123})
    assert not mu.check_busy()[0]
    assert mu.status()['last']['status'] == 'done'


def test_dead_worker_is_reported_interrupted_and_corrupt_state_does_not_hide_lock(isolated, monkeypatch):
    monkeypatch.setattr(mu, '_pid_alive', lambda *a: False)
    atomic_json(mu.LOGS / 'manual_update_20261103_130000.json',
                {'ts': '20261103_130000', 'status': 'running', 'pid': 123})
    assert mu.status()['last']['status'] == 'interrupted'
    (mu.LOGS / 'manual_update_20261103_140000.json').write_text('{')
    with process_lock(isolated / 'data/logs/daily_pipeline.lock'):
        assert mu.check_busy()[0]


def test_legacy_trigger_files_do_not_block_finished_task(isolated):
    mu.LOGS.mkdir(parents=True)
    (mu.LOGS / 'mu_trigger_20261103_130000.lock').write_text(json.dumps({'pid': 999}))
    assert not mu.check_busy()[0]


def test_get_endpoint_never_starts_a_pipeline(monkeypatch):
    from deck.deck_server import Handler
    monkeypatch.setattr(mu, 'start', lambda: pytest.fail('GET must not mutate'))
    handler = object.__new__(Handler)
    handler.path = '/api/manual_update'
    handler._send_json = lambda payload, code=200: (code, payload)
    code, payload = handler.do_GET()
    assert code == 405 and payload['ok'] is False
