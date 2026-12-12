# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Synthetic jobs/HTTP/launchd only. No market APIs or real databases are touched."""
import json
import subprocess
import sys
import time
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from data import automation_runtime as runtime


@pytest.fixture
def config():
    return deepcopy(runtime.settings())


def test_failed_and_issue_children_keep_their_status(tmp_path):
    script = tmp_path / 'child.py'
    script.write_text('import sys\nsys.exit(2)\n')
    job = {'id': 'child', 'script': 'child.py', 'timeout_s': 3}
    assert runtime.run_job(job, deadline=time.monotonic() + 5, base=tmp_path)['status'] == 'failed'
    script.write_text('import sys\nsys.exit(1)\n')
    assert runtime.run_job({**job, 'issue_exit_codes': [1]}, deadline=time.monotonic() + 5, base=tmp_path)['status'] == 'issues'
    script.write_text('print(\'{"status":"issues"}\')\n')
    assert runtime.run_job(job, deadline=time.monotonic() + 5, base=tmp_path)['status'] == 'issues'


@pytest.mark.skipif(sys.platform == 'win32', reason='POSIX process-group ownership')
def test_timeout_enforces_remaining_budget_and_reaps_own_descendants(tmp_path):
    marker = tmp_path / 'should_not_exist'
    script = tmp_path / 'child.py'
    script.write_text("import subprocess,sys,time\nsubprocess.Popen([sys.executable,'-c',"
                      + repr("import time,pathlib;time.sleep(1);pathlib.Path(" + repr(str(marker)) + ").touch()")
                      + "])\ntime.sleep(10)\n")
    started = time.monotonic()
    result = runtime.run_job({'id': 'child', 'script': 'child.py', 'timeout_s': 30},
                             deadline=started + .25, base=tmp_path)
    assert result['status'] == 'failed' and result['timed_out']
    assert time.monotonic() - started < 1.5
    time.sleep(1.1)
    assert not marker.exists(), 'grandchild must not outlive its timed-out job'


def test_exhausted_budget_does_not_spawn(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.subprocess, 'Popen', lambda *a, **k: pytest.fail('must not spawn'))
    result = runtime.run_job({'id': 'child'}, deadline=time.monotonic() - 1, base=tmp_path)
    assert result['status'] == 'skipped' and result['budget_exhausted']


def test_launchd_query_failure_is_unknown_not_uninstalled(config):
    state = runtime.scheduler_state('devdriver', config=config, platform='darwin',
                                    run=lambda *a, **k: SimpleNamespace(returncode=1, stdout='', stderr='permission denied'))
    assert state['registered'] is None and state['status'] == 'unknown'
    missing = runtime.scheduler_state('deck_guard', config=config, platform='darwin',
                                      run=lambda *a, **k: SimpleNamespace(returncode=113, stdout='', stderr='Could not find service'))
    assert missing['registered'] is False and missing['status'] == 'not_installed'


def test_launchd_reports_disable_and_last_failure(config):
    def query(command, **kwargs):
        text = 'state = not running\nlast exit code = 1\n' if command[1] == 'print' else '"com.dshquant.devdriver" => true'
        return SimpleNamespace(returncode=0, stdout=text, stderr='')
    state = runtime.scheduler_state('devdriver', config=config, platform='darwin', run=query)
    assert state['registered'] is True and state['enabled'] is False
    assert state['last_exit_code'] == 1 and state['process_state'] == 'not running'


def test_macos_breaker_does_not_pretend_to_change_launchd(config):
    result = runtime.set_windows_task('devdriver', False, config=config, platform='darwin',
                                      run=lambda *a, **k: pytest.fail('no OS mutation'))
    assert result['changed'] is False and 'STOP' in result['reason']


@pytest.fixture
def driver(tmp_path, monkeypatch, config):
    import dev_auto
    for attr, path in {'BASE': tmp_path, 'LOG_DIR': tmp_path / 'logs',
                       'STOP_FILE': tmp_path / 'STOP.md', 'STATE_FILE': tmp_path / 'logs/breaker_state.json',
                       'PROGRESS': tmp_path / '进度.md'}.items():
        monkeypatch.setattr(dev_auto, attr, path)
    monkeypatch.setattr(dev_auto, 'settings', lambda: config)
    return dev_auto


def test_stop_gates_update_without_changing_original_breaker(driver):
    driver.STOP_FILE.write_text('old STOP')
    driver.LOG_DIR.mkdir()
    driver.STATE_FILE.write_text('{"breaker":true,"reason":"old timeout"}')
    before = (driver.STOP_FILE.read_bytes(), driver.STATE_FILE.read_bytes())
    result = driver.run_update()
    assert result['status'] == 'skipped' and result['jobs'] == []
    assert before == (driver.STOP_FILE.read_bytes(), driver.STATE_FILE.read_bytes())
    assert not (driver.BASE / 'data/logs/daily_pipeline.lock').exists()


def test_corrupt_breaker_fails_closed(driver, monkeypatch):
    driver.LOG_DIR.mkdir()
    driver.STATE_FILE.write_text('not JSON')
    monkeypatch.setattr(driver, 'run_job', lambda **kw: pytest.fail('must not execute'))
    assert driver.run_update()['status'] == 'skipped'
    assert driver.STATE_FILE.read_text() == 'not JSON'


def test_real_failures_are_counted_and_remaining_jobs_stop(driver, config, monkeypatch):
    config['dev_auto']['max_errors_per_run'] = 2
    config['dev_auto']['jobs'] = [{'id': str(i)} for i in range(4)]
    calls = []
    def run(job, **kwargs):
        calls.append(job['id'])
        return {'name': job['id'], 'status': 'failed', 'reason': 'synthetic'}
    monkeypatch.setattr(driver, 'run_job', run)
    monkeypatch.setattr(driver, '_set_task', lambda value: {'changed': False})
    result = driver.run_update()
    assert result['status'] == 'failed' and calls == ['0', '1']
    assert [item['status'] for item in result['jobs']] == ['failed', 'failed', 'skipped', 'skipped']
    assert driver.breaker_active()


def test_unchanged_progress_is_not_an_inspection_failure(driver):
    driver.PROGRESS.write_text('stable healthy project')
    for _ in range(5):
        assert driver._check_no_progress() is False
    assert not driver.STATE_FILE.exists()


def test_busy_pipeline_keeps_the_other_owner_marker(driver, monkeypatch):
    from data.pipeline_runtime import process_lock
    monkeypatch.setattr(driver, 'run_job', lambda *a, **k: pytest.fail('busy pipeline must skip'))
    lock = driver.BASE / 'data/logs/daily_pipeline.lock'
    with process_lock(lock):
        before = lock.read_bytes()
        result = driver.run_update()
        assert result['status'] == 'skipped' and '运行锁' in result['reason']
        assert lock.read_bytes() == before


def test_system_status_separates_registered_from_paused(monkeypatch, config):
    from deck import system_live
    import dev_auto
    monkeypatch.setattr(runtime, 'settings', lambda: config)
    monkeypatch.setattr(runtime, 'scheduler_state', lambda *a, **k: {'status': 'registered', 'registered': True, 'enabled': True})
    monkeypatch.setattr(dev_auto, 'breaker_active', lambda: True)
    monkeypatch.setattr(dev_auto, '_read_state', lambda: {'reason': 'historical timeout'})
    monkeypatch.setattr(system_live, '_sched_cache', {'ts': 0, 'data': None})
    row = system_live._scheduled()['LWQuant-DevDriver']
    assert row['registered'] and row['enabled'] and row['execution_paused']
    assert row['pause_reason'] == 'historical timeout'
    monkeypatch.setattr(dev_auto, 'breaker_active', lambda: False)
    assert not system_live._scheduled()['LWQuant-DevDriver']['execution_paused']
    assert '暂停' not in system_live._scheduled()['LWQuant-DevDriver']['next']


def test_bounded_runner_preserves_full_file_logs(tmp_path):
    output = tmp_path / 'stdout.log'
    errors = tmp_path / 'stderr.log'
    with output.open('w') as stdout, errors.open('w') as stderr:
        result = runtime.run_bounded([sys.executable, '-c', 'import sys;print("first");print("last");print("error",file=sys.stderr);sys.exit(4)'],
                                     timeout=3, cwd=tmp_path, stdout=stdout, stderr=stderr)
    assert result.returncode == 4 and result.stdout is None
    assert output.read_text() == 'first\nlast\n' and errors.read_text() == 'error\n'


def test_bounded_runner_timeout_with_file_logs_is_still_bounded(tmp_path):
    output = tmp_path / 'stdout.log'
    with output.open('w') as stdout:
        with pytest.raises(subprocess.TimeoutExpired):
            runtime.run_bounded([sys.executable, '-u', '-c', 'import time;print("before timeout");time.sleep(10)'],
                                timeout=.2, cwd=tmp_path, stdout=stdout, stderr=stdout)
    assert 'before timeout' in output.read_text()


def test_probe_treats_paused_execution_as_actionable_even_with_http_200(config):
    from contextlib import nullcontext
    from data.automation_probe import inspect
    opener = SimpleNamespace(open=lambda *a, **kw: nullcontext(SimpleNamespace(status=200)))
    healthy_schedule = lambda *a, **kw: {'registered': True, 'enabled': True, 'status': 'registered', 'last_exit_code': 0}
    result = inspect(config, opener=opener, scheduler=healthy_schedule, breaker={'active': True, 'reason': 'old timeout'})
    assert result['status'] == 'issues' and result['breaker']['reason'] == 'old timeout'
    assert all(row['ok'] for row in result['http'])
    assert inspect(config, opener=opener, scheduler=healthy_schedule, breaker={'active': False})['status'] == 'success'


@pytest.mark.parametrize('flag', ['--sched', '--update'])
@pytest.mark.parametrize('status,expected', [('success', 0), ('issues', 0), ('skipped', 0), ('failed', 2)])
def test_driver_cli_distinguishes_findings_from_execution_failure(driver, monkeypatch, flag, status, expected):
    report = {'status': status, 'jobs': []}
    monkeypatch.setattr(driver, 'run_sched', lambda: report)
    monkeypatch.setattr(driver, 'run_update', lambda: report)
    monkeypatch.setattr(sys, 'argv', ['dev_auto.py', flag])
    assert driver.main() == expected
    assert report['status'] == status
