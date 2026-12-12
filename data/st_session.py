"""Serial, reusable, killable provider session for historical ST evidence.

The parent still reviews and applies the normal NULL-only CAS plans. Reusing a
login changes neither request concurrency nor the source/field validation.
"""
import argparse
import contextlib
import json
import queue
import socket
import subprocess
import sys
import threading
import time
import uuid

from data.config import BASE
from data.st_metadata import _FIELDS, _MARKER, _bs_code


class SessionFetcher:
    def __init__(self, config):
        self.config = config
        self.process = None
        self.events = None

    def __enter__(self):
        return self

    def _start(self):
        self.events = queue.Queue()
        self.process = subprocess.Popen(
            [sys.executable, '-B', '-m', 'data.st_session', '--socket-timeout', str(self.config['socket_timeout_s'])],
            cwd=BASE, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        process, events = self.process, self.events
        maximum = int(self.config['maximum_response_bytes'])
        def read():
            try:
                while True:
                    line = process.stdout.readline(maximum + 1)
                    if not line:
                        events.put(EOFError('ST会话已退出'))
                        return
                    if len(line) > maximum:
                        events.put(ValueError('ST响应超过配置上限'))
                        return
                    if line.startswith(_MARKER.encode()):
                        events.put(line)
            except Exception as exc:
                events.put(exc)
        threading.Thread(target=read, daemon=True, name='st-session-reader').start()

    def __call__(self, task, timeout, config):
        deadline = time.monotonic() + timeout
        request_id = uuid.uuid4().hex
        try:
            if self.process is None or self.process.poll() is not None:
                self.close()
                self._start()
            self.process.stdin.write((json.dumps({'request_id': request_id, 'task': task}) + '\n').encode())
            self.process.stdin.flush()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise queue.Empty
            event = self.events.get(timeout=remaining)
            if time.monotonic() >= deadline:
                raise queue.Empty
            if isinstance(event, Exception):
                raise event
            payload = json.loads(event[len(_MARKER):])
            if payload.get('request_id') != request_id:
                raise ValueError('ST会话响应归属不匹配')
            if payload.get('error'):
                raise RuntimeError(payload['error'])
            return event
        except queue.Empty as exc:
            self.close()
            raise TimeoutError('ST会话请求超时') from exc
        except BaseException:
            self.close()
            raise

    def close(self):
        process, self.process = self.process, None
        if process is None:
            return
        # Kill rather than wait on an SDK logout that could itself stall.
        if process.poll() is None:
            process.kill()
        process.wait()
        for handle in (process.stdin, process.stdout):
            if handle:
                handle.close()

    def __exit__(self, *args):
        self.close()


def serve(socket_timeout, sdk=None, stream=None, output=None):
    """One login, serial requests; stdout contains one framed response per task."""
    socket.setdefaulttimeout(socket_timeout)
    stream, output = stream or sys.stdin, output or sys.stdout
    with contextlib.redirect_stdout(sys.stderr):
        if sdk is None:
            import baostock as sdk
        logged_in = False
        try:
            for line in stream:
                request = json.loads(line)
                payload = {'request_id': request['request_id']}
                try:
                    if not logged_in:
                        login = sdk.login()
                        if login.error_code != '0':
                            raise RuntimeError('Baostock登录失败: ' + login.error_msg)
                        logged_in = True
                    task = request['task']
                    result = sdk.query_history_k_data_plus(
                        _bs_code(task['code']), ','.join(_FIELDS), start_date=task['start_date'],
                        end_date=task['end_date'], frequency='d', adjustflag='3')
                    if result.error_code != '0':
                        raise RuntimeError('Baostock历史ST查询失败: ' + result.error_msg)
                    rows = []
                    while result.error_code == '0' and result.next():
                        rows.append(result.get_row_data())
                    if result.error_code != '0':
                        raise RuntimeError('Baostock结果分页失败: ' + result.error_msg)
                    payload.update(fields=result.fields, rows=rows)
                except Exception as exc:
                    payload['error'] = type(exc).__name__ + ': ' + str(exc)[-1500:]
                output.write(_MARKER + json.dumps(payload) + '\n')
                output.flush()
        finally:
            if logged_in:
                sdk.logout()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--socket-timeout', required=True, type=float)
    serve(parser.parse_args().socket_timeout)
