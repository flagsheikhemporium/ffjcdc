# free signals: https://194-242-56-10.sslip.io/m/gh
"""Bounded read-only end-to-end HTTP benchmark; never logs response business data.

Run against the current server before and after a reload, for example:
  .venv/bin/python -B scripts/profile_decision_api.py --label before
All requests are GETs to a code-level read-route allowlist. The only writes are
local timing reports under the configured project output directory.
"""
import argparse
import concurrent.futures
import hashlib
import json
import math
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))
from data.config import load_config

# Security boundary: configuration may select read operations, never a GET that
# starts an update, triggers an export/backtest or performs an approval.
READ_ROUTES = frozenset(('/api/decision_context', '/api/live/actions'))
TIMING_STAGES = frozenset(('configuration', 'decision_cards', 'risk_policy', 'data_freshness',
                          'timing_and_signal', 'global_gate', 'candidate_risk', 'response_assembly'))


class NoRedirect(HTTPRedirectHandler):
    """A read route must never redirect the benchmark to a mutating GET."""
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


def settings(config=None):
    cfg = config if config is not None else load_config('api_performance', strict=True)
    url = urlsplit(cfg['base_url'])
    if (url.scheme != 'http' or url.hostname not in ('127.0.0.1', 'localhost', '::1')
            or url.username or url.password or url.path not in ('', '/') or url.query or url.fragment):
        raise ValueError('压测仅允许无凭据的本机 HTTP 根地址')
    for key in ('samples_per_level', 'warmup_requests', 'maximum_response_bytes'):
        value = cfg[key]
        if isinstance(value, bool) or not isinstance(value, int) or value < (0 if key == 'warmup_requests' else 1):
            raise ValueError('压测数量配置无效: ' + key)
    if not 1 <= cfg['samples_per_level'] <= 1000 or not 0 <= cfg['warmup_requests'] <= 20 or not 1 <= cfg['maximum_response_bytes'] <= 16000000:
        raise ValueError('压测数量超过安全上限')
    levels = cfg['concurrency']
    if not isinstance(levels, list) or not levels or len(levels) > 5:
        raise ValueError('压测并发列表无效')
    if any(isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 16 for n in levels):
        raise ValueError('压测并发必须为 1–16 的整数')
    if len(levels) != len(set(levels)):
        raise ValueError('压测并发列表不能重复')
    for key, maximum in [('request_timeout_seconds', 60), ('total_budget_seconds', 300)]:
        value = cfg[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 < value <= maximum:
            raise ValueError('压测时间预算无效: ' + key)
    targets = cfg['targets']
    if (not isinstance(targets, list) or not targets or len(targets) > 4
            or any(not isinstance(target, dict) or not isinstance(target.get('name'), str)
                   or not target['name'] or target.get('path') not in READ_ROUTES for target in targets)):
        raise ValueError('压测仅允许受支持的只读路由')
    limits = cfg['acceptance']
    for key in ('max_error_rate', 'max_p95_ms'):
        value = limits[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError('性能验收门槛无效')
    if not 0 <= limits['max_error_rate'] <= 1 or limits['max_p95_ms'] <= 0:
        raise ValueError('性能验收门槛无效')
    output = (BASE / cfg['output_dir']).resolve()
    if not output.is_relative_to((BASE / 'output').resolve()):
        raise ValueError('性能报告必须位于项目 output 内')
    return cfg


def percentile(values, quantile):
    """Linear interpolation; explicitly defined rather than rounding small n."""
    if not values:
        return None
    ordered = sorted(values)
    index = (len(ordered) - 1) * quantile
    low = int(index)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (index - low)


def sample(base_url, path, cfg, deadline):
    started = time.perf_counter()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return {'sent': False, 'error': 'budget_exhausted'}
    result = {'sent': True, 'status': None, 'error': None, 'bytes': 0}
    try:
        request = Request(base_url.rstrip('/') + path, headers={'Accept': 'application/json', 'Cache-Control': 'no-cache'}, method='GET')
        # Loopback requests must never be sent to an environment HTTP proxy.
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=min(cfg['request_timeout_seconds'], remaining)) as response:
            result['status'] = response.status
            body = response.read(cfg['maximum_response_bytes'] + 1)
            if len(body) > cfg['maximum_response_bytes']:
                raise ValueError('response_size_limit')
            result['bytes'] = len(body)
            data = json.loads(body)
        if not isinstance(data, dict) or data.get('ok') is not True:
            raise ValueError('invalid_or_unavailable_response')
        if path == '/api/decision_context' and not isinstance(data.get('allow_buy'), bool):
            raise ValueError('missing_decision_contract')
        # Numeric timings only: no stock identities, positions, prices or notes.
        performance = data.get('performance')
        if isinstance(performance, dict):
            stage = performance.get('stages_ms')
            result['server_stages_ms'] = {key: value for key, value in stage.items()
                if key in TIMING_STAGES and isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0} if isinstance(stage, dict) else {}
            total = performance.get('total_ms')
            if isinstance(total, (int, float)) and not isinstance(total, bool) and math.isfinite(total) and total >= 0:
                result['server_total_ms'] = total
    except HTTPError as exc:
        result.update(status=exc.code, error='http_' + str(exc.code))
    except Exception as exc:
        # Error type is sufficient and cannot leak response data or credentials.
        result['error'] = type(exc).__name__
    result['elapsed_ms'] = round((time.perf_counter() - started) * 1000, 4)
    return result


def distribution(values):
    return {'n': len(values), 'p50_ms': round(percentile(values, .5), 4) if values else None,
            'p95_ms': round(percentile(values, .95), 4) if values else None,
            'max_ms': round(max(values), 4) if values else None}


def measure(target, concurrency, cfg, deadline, fetch=sample):
    started = time.monotonic()
    results = []
    requested = cfg['samples_per_level']
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        pending, submitted = set(), 0
        while pending or submitted < requested:
            while submitted < requested and len(pending) < concurrency and time.monotonic() < deadline:
                pending.add(pool.submit(fetch, cfg['base_url'], target['path'], cfg, deadline))
                submitted += 1
            if not pending:
                break
            done, pending = concurrent.futures.wait(pending, return_when=concurrent.futures.FIRST_COMPLETED)
            results.extend(task.result() for task in done)
    sent = [row for row in results if row.get('sent')]
    success = [row for row in sent if not row.get('error')]
    errors = Counter(row['error'] for row in sent if row.get('error'))
    duration = time.monotonic() - started
    stages = sorted({key for row in success for key in row.get('server_stages_ms', {})})
    stage_stats = {name: distribution([row['server_stages_ms'][name] for row in success if name in row.get('server_stages_ms', {})]) for name in stages}
    server = distribution([row['server_total_ms'] for row in success if 'server_total_ms' in row])
    latency = distribution([row['elapsed_ms'] for row in sent])
    error_rate = len([row for row in sent if row.get('error')]) / len(sent) if sent else None
    complete = len(sent) == requested
    accepted = complete and error_rate <= cfg['acceptance']['max_error_rate'] and latency['p95_ms'] <= cfg['acceptance']['max_p95_ms']
    return {'target': target['name'], 'path': target['path'], 'concurrency': concurrency,
            'requested': requested, 'sent': len(sent), 'successful': len(success),
            'complete': complete, 'error_rate': error_rate, 'errors': dict(errors),
            'http_statuses': dict(Counter(str(row['status']) for row in sent)),
            'wall_seconds': round(duration, 4), 'throughput_per_second': round(len(sent) / duration, 3) if duration else None,
            'end_to_end': latency, 'server_total': server, 'server_stages': stage_stats,
            'largest_stage_p50': max(stage_stats, key=lambda key: stage_stats[key]['p50_ms']) if stages else None,
            'response_bytes': {'min': min((row['bytes'] for row in success), default=None), 'max': max((row['bytes'] for row in success), default=None)},
            'accepted': accepted}


def benchmark(cfg, label, fetch=sample):
    cfg = settings(cfg)
    started = time.monotonic()
    deadline = started + cfg['total_budget_seconds']
    cold, rounds, warmup_errors = [], [], 0
    for target in cfg['targets']:
        cold.append({'path': target['path'], **fetch(cfg['base_url'], target['path'], cfg, deadline)})
        for _ in range(cfg['warmup_requests']):
            if time.monotonic() >= deadline:
                break
            warmup_errors += bool(fetch(cfg['base_url'], target['path'], cfg, deadline).get('error'))
        for concurrency in cfg['concurrency']:
            rounds.append(measure(target, concurrency, cfg, deadline, fetch))
    fingerprint = hashlib.sha256(json.dumps(cfg, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    sources = {name: hashlib.sha256((BASE / name).read_bytes()).hexdigest()
               for name in ('risk/decision_gate.py', 'data/pipeline_runtime.py', 'scripts/profile_decision_api.py')}
    return {'schema': 'decision-http-performance-v1', 'label': label,
            'measured_at': datetime.now(timezone.utc).isoformat(), 'base_url': cfg['base_url'],
            'configuration_sha256': fingerprint, 'client_source_sha256': sources, 'settings': cfg,
            'elapsed_seconds': round(time.monotonic() - started, 4), 'warmup_errors': warmup_errors,
            'initial_requests': cold, 'rounds': rounds, 'accepted': bool(rounds) and all(row['accepted'] for row in rounds) and warmup_errors == 0 and all(row.get('sent') and not row.get('error') for row in cold),
            'limits': ['Initial request is first in this client run, not proof of a cold server/OS cache.',
                       'Client source hashes identify files on disk, not code already loaded by an existing server.',
                       'Read-only loopback load; no production trade or approval is issued.',
                       'Changing datasets or concurrent background work can affect comparisons.',
                       'Passing configured latency/error budgets does not certify data quality or permit trading.']}


def save(report):
    output = (BASE / report['settings']['output_dir']).resolve()
    output.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')
    label = ''.join(c for c in report['label'] if c.isalnum() or c in '_-')[:60] or 'measurement'
    path = output / ('decision_http_' + label + '_' + stamp + '.json')
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--label', required=True)
    parser.add_argument('--base-url', help='Override the configured loopback server URL')
    args = parser.parse_args()
    cfg = load_config('api_performance', strict=True)
    if args.base_url:
        cfg['base_url'] = args.base_url
    report = benchmark(cfg, args.label)
    path = save(report)
    print(json.dumps({'report': str(path), 'accepted': report['accepted'], 'elapsed_seconds': report['elapsed_seconds'],
                      'rounds': [{key: row[key] for key in ('target', 'concurrency', 'sent', 'error_rate', 'end_to_end', 'largest_stage_p50', 'accepted')} for row in report['rounds']]}, ensure_ascii=False))
    return 0 if report['accepted'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
