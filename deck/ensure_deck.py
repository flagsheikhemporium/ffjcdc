"""Independent Deck guard. A failing occupied port requires review; never kill by name."""
import argparse
import json
import logging
from logging.handlers import RotatingFileHandler
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from data.automation_runtime import settings
from data.pipeline_runtime import PipelineBusy, atomic_json, process_lock


def health(config=None):
    cfg = config or settings()['deck_guard']
    result = {'healthy': False, 'listening': False}
    try:
        with socket.create_connection((cfg['host'], int(cfg['port'])), timeout=float(cfg['connect_timeout_s'])):
            result['listening'] = True
    except OSError:
        return {**result, 'reason': '端口未监听'}
    try:
        url = f"http://{cfg['host']}:{cfg['port']}{cfg['health_path']}"
        # Local diagnostics must not inherit a remote HTTP proxy.
        with build_opener(ProxyHandler({})).open(url, timeout=float(cfg['request_timeout_s'])) as response:
            payload = json.load(response)
            valid = response.status == 200 and isinstance(payload, dict) and all(key in payload for key in cfg['identity_keys'])
        return {**result, 'healthy': valid, 'reason': '健康' if valid else '响应不符合Deck身份',
                'deck_pid': payload.get('deck_pid') if isinstance(payload, dict) else None}
    except Exception as exc:
        return {**result, 'reason': f'Deck健康检查失败: {type(exc).__name__}'}


def _logger(cfg):
    path = BASE / cfg['log_file']
    path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger('deck_guard')
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    handler = RotatingFileHandler(path, maxBytes=int(cfg['log_max_bytes']),
                                  backupCount=int(cfg['log_backup_count']), encoding='utf-8')
    handler.setFormatter(logging.Formatter('[%(asctime)s] %(message)s'))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger


def _start(cfg, logger):
    startup_timeout = float(cfg['startup_timeout_s'])
    poll_interval = float(cfg['poll_interval_s'])
    if startup_timeout < 0 or poll_interval <= 0:
        raise ValueError('startup_timeout_s必须非负且poll_interval_s必须为正数')
    script = (BASE / cfg['entry_script']).resolve()
    script.relative_to(BASE.resolve())
    command = [sys.executable, '-u', str(script), '--port', str(cfg['port'])]
    creation = {'start_new_session': True} if sys.platform != 'win32' else {'creationflags': subprocess.CREATE_NO_WINDOW}
    with (BASE / cfg['log_file']).open('a', encoding='utf-8') as output:
        child = subprocess.Popen(command, cwd=str(BASE), stdout=output, stderr=output, **creation)
    deadline = time.monotonic() + startup_timeout
    ready = False
    try:
        while time.monotonic() < deadline:
            check = health(cfg)
            if check['healthy']:
                ready = True
                return {**check, 'status': 'started', 'started_pid': child.pid}
            if child.poll() is not None:
                return {**check, 'status': 'failed', 'reason': f'本次启动子进程退出({child.returncode})'}
            time.sleep(min(poll_interval, max(0, deadline - time.monotonic())))
        return {'healthy': False, 'status': 'failed', 'reason': '本次启动未在配置时限内就绪', 'started_pid': child.pid}
    finally:
        # Cleanup also covers configuration/health exceptions after spawning.
        # Existing services are never discovered or terminated by this path.
        if not ready and child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
            logger.error('本次启动PID=%s未就绪，已回收该子进程', child.pid)



def run_guard():
    cfg = settings()['deck_guard']
    logger = _logger(cfg)
    result = {'updated_at': datetime.now().isoformat(timespec='seconds')}
    try:
        with process_lock(BASE / cfg['lock_file']):
            check = health(cfg)
            if check['healthy']:
                result.update(check, status='healthy')
            elif check['listening']:
                result.update(check, status='blocked', reason='端口已占用但Deck未通过身份/健康验证；保留现有进程，请人工核查')
            else:
                result.update(_start(cfg, logger))
    except PipelineBusy:
        result.update(status='skipped', healthy=False, reason='另一守护任务持有运行锁')
    except Exception as exc:
        result.update(status='failed', healthy=False, reason=f'{type(exc).__name__}: {exc}')
    logger.info('%s %s', result['status'], result.get('reason', ''))
    atomic_json(BASE / cfg['report_file'], result)
    return result


def ensure():
    return bool(run_guard().get('healthy'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='只读检查；不启动、终止或记录状态')
    args = parser.parse_args()
    result = health() if args.check else run_guard()
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get('healthy') or result.get('status') == 'skipped' else 1


if __name__ == '__main__':
    sys.exit(main())
