"""Provider session reuse preserves task ownership and normal evidence checks."""
import io
import json
import socket
from types import SimpleNamespace

import pytest

from data.st_metadata import _FIELDS, _MARKER, parse_response
from data.st_session import serve, SessionFetcher


class SDK:
    def __init__(self):
        self.logins = self.logouts = 0
        self.calls = []
    def login(self):
        self.logins += 1
        return SimpleNamespace(error_code='0', error_msg='')
    def logout(self):
        self.logouts += 1
    def query_history_k_data_plus(self, code, fields, **kwargs):
        self.calls.append(code)
        result = SimpleNamespace(error_code='0', error_msg='', fields=_FIELDS)
        items = iter([True, False])
        result.next = lambda: next(items)
        result.get_row_data = lambda: [kwargs['start_date'], code, '0', '1']
        return result


def task(code):
    return {'code': code, 'adjust': 'qfq', 'start_date': '2025-01-02', 'end_date': '2025-01-02'}


def run_worker(sdk, tasks):
    requests = [{'request_id': str(i), 'task': item} for i, item in enumerate(tasks)]
    stream = io.StringIO(''.join(json.dumps(item) + '\n' for item in requests))
    output = io.StringIO()
    original = socket.getdefaulttimeout()
    try:
        serve(.1, sdk=sdk, stream=stream, output=output)
    finally:
        socket.setdefaulttimeout(original)
    return output.getvalue().splitlines(keepends=True)


def test_one_login_serves_serial_tasks_with_independent_evidence():
    sdk = SDK()
    tasks = [task('600001.SH'), task('000001.SZ')]
    lines = run_worker(sdk, tasks)
    assert sdk.logins == sdk.logouts == 1
    assert sdk.calls == ['sh.600001', 'sz.000001']
    for i, (line, item) in enumerate(zip(lines, tasks)):
        assert json.loads(line[len(_MARKER):])['request_id'] == str(i)
        assert parse_response(line.encode(), item) == {'2025-01-02': 0}


def test_login_blacklist_is_preserved_in_framed_error():
    sdk = SDK()
    sdk.login = lambda: SimpleNamespace(error_code='1', error_msg='blacklisted')
    lines = run_worker(sdk, [task('600001.SH')])
    assert 'blacklisted' in json.loads(lines[0][len(_MARKER):])['error']
    assert sdk.logouts == 0


def test_parent_timeout_kills_the_session(monkeypatch):
    class Events:
        def get(self, timeout):
            import queue
            raise queue.Empty
    class Child:
        stdin = io.BytesIO()
        stdout = io.BytesIO()
        killed = False
        def poll(self): return None
        def kill(self): self.killed = True
        def wait(self): return 0
    fetcher = SessionFetcher({})
    child = Child()
    fetcher.process, fetcher.events = child, Events()
    with pytest.raises(TimeoutError):
        fetcher(task('600001.SH'), .01, {})
    assert child.killed and fetcher.process is None


@pytest.mark.parametrize('late_stage', ['send', 'receive'])
def test_parent_rejects_response_after_request_deadline(monkeypatch, late_stage):
    clock = [0.0]
    request = {}
    monkeypatch.setattr('data.st_session.time.monotonic', lambda: clock[0])
    class Input(io.BytesIO):
        def write(self, raw):
            request.update(json.loads(raw))
            if late_stage == 'send':
                clock[0] = 2.0
            return len(raw)
    class Events:
        def get(self, timeout):
            if late_stage == 'receive':
                clock[0] = 2.0
            return (_MARKER + json.dumps({'request_id': request['request_id'],
                     'fields': _FIELDS, 'rows': []})).encode()
    class Child:
        stdin = Input()
        stdout = io.BytesIO()
        killed = False
        def poll(self): return None
        def kill(self): self.killed = True
        def wait(self): return 0
    fetcher = SessionFetcher({})
    child = Child()
    fetcher.process, fetcher.events = child, Events()
    with pytest.raises(TimeoutError):
        fetcher(task('600001.SH'), 1.0, {})
    assert child.killed and fetcher.process is None
