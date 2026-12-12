# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Bounded child jobs and read-only scheduler inspection for local automation."""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from data.config import BASE, load_config


def settings():
    return load_config('automation', strict=True)


def scheduler_state(key, *, config=None, platform=None, run=subprocess.run):
    config = config or settings()
    item = config['schedules'][key]
    platform = platform or sys.platform
    result = {'key': key, 'name': item['windows_name'], 'description': item['description'],
              'label': item['launchd_label'], 'registered': None, 'enabled': None, 'status': 'unknown'}
    try:
        if platform == 'darwin':
            target = f"gui/{os.getuid()}/{item['launchd_label']}"
            process = run(['launchctl', 'print', target], capture_output=True, text=True, timeout=8)
            if process.returncode == 113 or 'Could not find service' in process.stderr:
                return {**result, 'registered': False, 'status': 'not_installed'}
            if process.returncode:
                return {**result, 'reason': 'launchctl查询失败，不能据此判定未安装'}
            text = process.stdout
            disabled = run(['launchctl', 'print-disabled', f'gui/{os.getuid()}'],
                           capture_output=True, text=True, timeout=8)
            if disabled.returncode:
                return {**result, 'registered': True, 'reason': '已注册，无法确认启用状态'}
            import re
            match = re.search(r'"' + re.escape(item['launchd_label']) + r'"\s*=>\s*(true|false)', disabled.stdout)
            enabled = not bool(match and match[1] == 'true')
            state = re.search(r'^\s*state = (.+)$', text, re.M)
            exit_code = re.search(r'^\s*last exit code = (-?\d+)', text, re.M)
            return {**result, 'registered': True, 'enabled': enabled,
                    'status': 'registered' if enabled else 'disabled',
                    'process_state': state[1] if state else None,
                    'last_exit_code': int(exit_code[1]) if exit_code else None}
        if platform.startswith('win'):
            process = run(['schtasks', '/Query', '/TN', item['windows_name'], '/FO', 'LIST', '/V'],
                          capture_output=True, text=True, encoding='gbk', errors='replace', timeout=8)
            if process.returncode:
                return {**result, 'reason': 'schtasks查询失败，不能据此判定禁用'}
            enabled = not any(word in process.stdout for word in ['Disabled', '禁用'])
            return {**result, 'registered': True, 'enabled': enabled,
                    'status': 'registered' if enabled else 'disabled'}
        return {**result, 'status': 'unsupported'}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {**result, 'reason': f'调度查询不可用: {type(exc).__name__}'}


def set_windows_task(key, enabled, *, config=None, platform=None, run=subprocess.run):
    """Only explicit stop/reset calls use this; macOS task registration is untouched."""
    config = config or settings()
    platform = platform or sys.platform
    if not platform.startswith('win'):
        return {'changed': False, 'reason': '本平台仅通过STOP控制执行；launchd注册保持原样'}
    process = run(['schtasks', '/Change', '/TN', config['schedules'][key]['windows_name'],
                   '/Enable' if enabled else '/Disable'], capture_output=True, timeout=8)
    return {'changed': process.returncode == 0}


def run_bounded(command, *, timeout, cwd=None, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=None):
    """Run a command in its own group, preserving supplied full-log streams.

    Return CompletedProcess on any exit code. TimeoutExpired is raised only
    after reclaiming this child's group; stdout/stderr are captured by default,
    or streamed directly when callers provide file handles. No unrelated PID is
    discovered or signalled. A separate session is created even for log streams.
    """
    if float(timeout) <= 0:
        raise ValueError('timeout must be positive')
    creation = {'start_new_session': True} if os.name != 'nt' else {
        'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, 'CREATE_NO_WINDOW', 0)}
    child = subprocess.Popen(command, cwd=cwd, env=env, stdout=stdout, stderr=stderr,
                             text=True, encoding='utf-8', errors='replace', **creation)
    try:
        output, errors = child.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as expired:
        if os.name == 'nt':
            try:
                subprocess.run(['taskkill', '/PID', str(child.pid), '/T', '/F'], capture_output=True, timeout=8)
            except (OSError, subprocess.TimeoutExpired):
                pass
            finally:
                if child.poll() is None:
                    child.kill()
        else:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            output, errors = child.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            # A descendant may explicitly detach and inherit a pipe. Do not
            # block the owner indefinitely waiting for an unowned process.
            for stream in (child.stdout, child.stderr):
                if stream is not None:
                    stream.close()
            output, errors = expired.output, expired.stderr
        raise subprocess.TimeoutExpired(command, timeout, output=output, stderr=errors) from None
    return subprocess.CompletedProcess(command, child.returncode, output, errors)


def run_job(job, *, deadline, base=BASE, clock=time.monotonic):
    """An isolated child cannot monopolize the parent or outlive its job timeout."""
    started = clock()
    available = deadline - started
    result = {'name': job['id'], 'status': 'skipped', 'reason': '', 'duration_seconds': 0}
    if not job.get('enabled', True):
        return {**result, 'reason': '配置禁用'}
    if available <= 0:
        return {**result, 'reason': '本轮预算已耗尽', 'budget_exhausted': True}
    try:
        timeout = min(float(job['timeout_s']), available)
        if timeout <= 0:
            raise ValueError('任务timeout_s必须为正数')
        script = (Path(base) / job['script']).resolve()
        script.relative_to(Path(base).resolve())
        command = [sys.executable, '-X', 'utf8', str(script), *map(str, job.get('arguments', []))]
        child = run_bounded(command, cwd=str(base), timeout=timeout)
        output, errors = child.stdout, child.stderr
        status = 'success' if child.returncode == 0 else ('issues' if child.returncode in job.get('issue_exit_codes', []) else 'failed')
        result.update(status=status, returncode=child.returncode, reason=' | '.join((errors or output).strip().splitlines()[-3:])[:600])
        try:
            payload = json.loads(output)
            if payload.get('status') in {'issues', 'failed'}:
                result['status'] = payload['status']
        except (ValueError, AttributeError):
            pass
    except subprocess.TimeoutExpired:
        result.update(status='failed', reason=f'任务超时（{timeout:g}s），仅回收本任务子进程组', timed_out=True)
    except Exception as exc:
        result.update(status='failed', reason=f'{type(exc).__name__}: {exc}'[:300])
    result['duration_seconds'] = round(clock() - started, 3)
    return result
