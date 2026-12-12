# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Guard checks use fake sockets/processes; no live server is killed or started."""
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from deck import ensure_deck as guard


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(guard, 'BASE', tmp_path)
    return guard.settings()['deck_guard']


def test_occupied_unhealthy_port_is_not_killed_or_replaced(isolated, monkeypatch):
    monkeypatch.setattr(guard, 'health', lambda cfg: {'healthy': False, 'listening': True})
    monkeypatch.setattr(guard.subprocess, 'Popen', lambda *a, **kw: pytest.fail('must preserve existing server'))
    result = guard.run_guard()
    assert result['status'] == 'blocked' and not result['healthy']


def test_healthy_deck_is_preserved(isolated, monkeypatch):
    monkeypatch.setattr(guard, 'health', lambda cfg: {'healthy': True, 'listening': True, 'deck_pid': 123})
    monkeypatch.setattr(guard.subprocess, 'Popen', lambda *a, **kw: pytest.fail('must not replace healthy server'))
    assert guard.run_guard()['status'] == 'healthy'


def test_http_200_from_another_service_fails_identity(isolated, monkeypatch):
    import io
    monkeypatch.setattr(guard.socket, 'create_connection', lambda *a, **kw: nullcontext())
    response = io.BytesIO(b'{"different_application":true}')
    response.status = 200
    monkeypatch.setattr(guard, 'build_opener', lambda *a: SimpleNamespace(open=lambda *a, **kw: response))
    result = guard.health(isolated)
    assert result['listening'] and not result['healthy']


def test_startup_timeout_terminates_only_its_own_child(isolated, monkeypatch):
    calls = []
    own = SimpleNamespace(pid=456, poll=lambda: None, terminate=lambda: calls.append('terminate456'), wait=lambda **kw: 0)
    monkeypatch.setattr(guard.subprocess, 'Popen', lambda *a, **kw: own)
    monkeypatch.setattr(guard, 'health', lambda cfg: {'healthy': False, 'listening': False})
    isolated['startup_timeout_s'] = 0
    (guard.BASE / 'deck').mkdir()
    (guard.BASE / 'deck/deck_server.py').touch()
    logger = guard._logger(isolated)
    result = guard._start(isolated, logger)
    assert result['status'] == 'failed' and calls == ['terminate456']


def test_guard_honors_another_guard_lock(isolated, monkeypatch):
    from data.pipeline_runtime import process_lock
    monkeypatch.setattr(guard, 'health', lambda cfg: pytest.fail('another owner already checking'))
    lock = guard.BASE / isolated['lock_file']
    with process_lock(lock):
        before = lock.read_bytes()
        assert guard.run_guard()['status'] == 'skipped'
        assert lock.read_bytes() == before


def test_exception_after_spawn_also_reclaims_only_its_own_child(isolated, monkeypatch):
    calls = []
    own = SimpleNamespace(pid=789, poll=lambda: None, terminate=lambda: calls.append(789), wait=lambda **kw: 0)
    monkeypatch.setattr(guard.subprocess, 'Popen', lambda *a, **kw: own)
    monkeypatch.setattr(guard, 'health', lambda cfg: (_ for _ in ()).throw(ValueError('synthetic')))
    (guard.BASE / 'deck').mkdir()
    (guard.BASE / 'deck/deck_server.py').touch()
    with pytest.raises(ValueError):
        guard._start(isolated, guard._logger(isolated))
    assert calls == [789]
