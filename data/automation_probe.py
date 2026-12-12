# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Read-only HTTP/scheduler inspection. Only the inspection JSON report is written."""
import json
import sys
from datetime import datetime
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from data.automation_runtime import scheduler_state, settings
from data.pipeline_runtime import atomic_json


def inspect(config=None, *, opener=None, scheduler=scheduler_state, breaker=None):
    config = config or settings()
    cfg = config['inspection']
    opener = opener or build_opener(ProxyHandler({}))
    checks = []
    for item in cfg['endpoints']:
        try:
            with opener.open(cfg['base_url'].rstrip('/') + item['path'], timeout=float(cfg['request_timeout_s'])) as response:
                checks.append({'path': item['path'], 'ok': response.status == int(item['status']), 'status': response.status})
        except Exception as exc:
            checks.append({'path': item['path'], 'ok': False, 'reason': type(exc).__name__})
    schedules = {key: scheduler(key, config=config) for key in cfg['require_schedules']}
    if breaker is None:
        from dev_auto import breaker_active, _read_state
        breaker = {'active': breaker_active(), 'reason': _read_state().get('reason')}
    issues = [key for key, value in schedules.items() if value['registered'] is not True or value['enabled'] is not True
              or value.get('last_exit_code') not in (None, 0)]
    return {'updated_at': datetime.now().isoformat(timespec='seconds'),
            'status': 'issues' if breaker['active'] or issues or any(not item['ok'] for item in checks) else 'success',
            'breaker': breaker,
            'http': checks, 'schedules': schedules, 'schedule_issues': issues}


def main():
    config = settings()
    result = inspect(config)
    atomic_json(BASE / config['inspection']['report_file'], result)
    print(json.dumps(result, ensure_ascii=False))
    return 0  # Findings are returned as status=issues, not a broken inspector.


if __name__ == '__main__':
    sys.exit(main())
