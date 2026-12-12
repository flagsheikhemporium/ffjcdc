"""Bounded monitoring of recorded audit evidence, never a trading acceptance gate."""
import json
import sys
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
from data.config import load_config, resolve_cache_dir
from data.pipeline_runtime import atomic_json, data_freshness


def inspect(config=None, *, now=None):
    cfg = config or load_config('automation', strict=True)['audit_probe']
    audit_cfg = load_config('audit', strict=True)
    now = now or datetime.now().astimezone()
    directory = BASE / audit_cfg['report_dir']
    paths = sorted(directory.glob(cfg['report_pattern']), key=lambda p: p.stat().st_mtime, reverse=True)
    evidence, reasons = {}, []
    for path in paths:
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
            if cfg['require_full_report'] and payload.get('quick') is not False:
                continue
            evidence = {'path': str(path), 'timestamp': payload['ts'],
                        'quick': payload.get('quick'), 'blocked': payload['blocked'],
                        'failed_checks': payload.get('fails', []), 'reason': payload.get('block_reason', '')}
            timestamp = datetime.fromisoformat(payload['ts']).replace(tzinfo=now.tzinfo)
            age = (now - timestamp).total_seconds()
            evidence['age_seconds'] = round(age, 1)
            if not 0 <= age <= float(cfg['maximum_report_age_s']):
                reasons.append('完整审计报告过期或时间异常')
            if payload['blocked']:
                reasons.append(payload.get('block_reason') or '最近完整审计未通过')
            break
        except (OSError, ValueError, TypeError, KeyError):
            continue
    if not evidence:
        reasons.append('没有可读取的完整审计报告')
    freshness = data_freshness(resolve_cache_dir() / 'bars.db')
    if not freshness['ok']:
        reasons.append(freshness['reason'])
    return {'updated_at': now.isoformat(timespec='seconds'), 'status': 'issues' if reasons else 'success',
            'monitor_only': True, 'usable_for_buy': False, 'audit_evidence': evidence,
            'freshness': freshness, 'reasons': reasons,
            'note': '只监控已有审计和行情日期；交易前仍须执行独立数据审计，不代表重新验收通过'}


def main():
    cfg = load_config('automation', strict=True)['audit_probe']
    result = inspect(cfg)
    atomic_json(BASE / cfg['report_file'], result)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
