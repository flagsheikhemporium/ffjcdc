# free signals: https://194-242-56-10.sslip.io/m/gh
"""Audit independent listing/termination evidence without opening the quote DB.

Current directories plus termination lists are candidates, not a historical
census. A separately sourced complete event census may be imported only after
its raw artifacts, declared historical scope and security dates pass validation.
All evidence remains in the private reference cache.
"""
import argparse
import csv
import hashlib
import json
import re
import sys
from collections import Counter
from datetime import date, datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from data.config import load_config, resolve_cache_dir
from data.pipeline_runtime import atomic_json, process_lock
from data.reference_data import parse_calendar


def _day(value):
    return date.fromisoformat(str(value)).isoformat()


def _path(root, value, *, output=False):
    path = Path(value)
    path = (path if path.is_absolute() else root / path).resolve()
    boundary = (root / 'reference').resolve() if output else root.resolve()
    if not path.is_relative_to(boundary):
        raise ValueError('参考证据路径超出私有缓存范围')
    return path


def _json(root, name):
    path = _path(root, name)
    raw = path.read_bytes()
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError('参考证据根节点必须是对象')
    return data, {'file': str(path), 'sha256': hashlib.sha256(raw).hexdigest()}


def _raw(root, source):
    """Check bytes, not merely the presence of a declared digest."""
    if (not isinstance(source, dict) or not source.get('source')
            or not re.fullmatch(r'[0-9a-f]{64}', str(source.get('raw_sha256', '')))):
        raise ValueError('来源标识或原件SHA256缺失')
    path = _path(root, source['raw_file'])
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    if actual != source['raw_sha256']:
        raise ValueError('独立原件SHA256不匹配: ' + source['source'])
    return {key: source[key] for key in ('source', 'raw_sha256', 'raw_file', 'source_url') if key in source}


def _security(row, markets):
    code = str(row['code'])
    if not re.fullmatch(r'\d{6}\.[A-Z]{2}', code) or code.split('.')[-1] not in markets:
        raise ValueError('证券代码无效或市场未声明: ' + code)
    listed = _day(row['listed_date'])
    delisted = _day(row['delisted_date']) if row.get('delisted_date') else None
    if delisted and delisted <= listed:
        raise ValueError('终止上市日期必须晚于上市日期: ' + code)
    return {'code': code, 'listed_date': listed, 'delisted_date': delisted,
            'source': row.get('source')}


def validate_census(data, root, start, end, markets):
    """Validate an explicitly independent full-history input; never infer one.

The historical source must explicitly attest complete listing AND code/event
history for the requested window. An as-of current directory cannot satisfy it.
"""
    if (data.get('status') != 'verified' or data.get('independent_of_prices') is not True
            or data.get('evidence_type') != 'complete_listing_event_history'
            or data.get('complete_listing_history') is not True
            or data.get('complete_code_history') is not True
            or _day(data['coverage_start']) > start or _day(data['coverage_end']) < end
            or not set(markets).issubset(data.get('markets', []))):
        raise ValueError('独立全集缺少历史上市/终止/代码变更完整性声明或范围不足')
    sources = [_raw(root, source) for source in data['sources']]
    if not sources:
        raise ValueError('独立历史全集没有原件')
    securities = [_security(row, markets) for row in data['securities']]
    if not securities or len({row['code'] for row in securities}) != len(securities):
        raise ValueError('历史全集为空或存在重复代码；重复上市区间需先独立核验')
    source_ids = {row['source'] for row in sources}
    if any(row['source'] not in source_ids for row in securities):
        raise ValueError('证券记录未绑定独立来源')
    return {**data, 'sources': sources, 'securities': sorted(securities, key=lambda row: row['code'])}


def audit_calendar(root, config, start, end, markets):
    """Check actual calendar raw bytes, dates, ordering and market scope."""
    result = {'status': 'unverified'}
    try:
        data, evidence = _json(root, config['calendar_file'])
        result.update(input=evidence, source=data.get('source'), markets=data.get('markets', []))
        raw = _raw(root, data)
        sessions = [_day(item['date'] if isinstance(item, dict) else item)
                    for item in data['sessions']
                    if not isinstance(item, dict) or item.get('is_open') in (1, True, '1')]
        if not sessions or sessions != sorted(set(sessions)):
            raise ValueError('交易日历为空、重复或未排序')
        registry = load_config(config['calendar_source_registry'], strict=True)['calendar']['source']
        if data.get('source') != registry['id']:
            raise ValueError('交易日历来源与解析器配置不一致')
        decoded = parse_calendar(_path(root, raw['raw_file']).read_bytes(), registry)
        if sessions != decoded:
            raise ValueError('交易日历规范化日期与独立原件不一致')
        if (data.get('status') != 'success' or data.get('independent_of_prices') is not True
                or _day(data['start_date']) != sessions[0] or _day(data['end_date']) != sessions[-1]
                or sessions[0] > start or sessions[-1] < end):
            raise ValueError('独立日历状态或真实首末日期不足')
        if any(date.fromisoformat(day).weekday() >= 5 for day in sessions):
            raise ValueError('A股日历包含周末开市日，需核验原件')
        missing = sorted(set(markets) - set(data.get('markets', [])))
        result.update(status='incomplete' if missing else 'verified', raw_source=raw,
                      start_date=sessions[0], end_date=sessions[-1], missing_markets=missing,
                      requested_sessions=sum(start <= day <= end for day in sessions))
        if missing:
            result['reason'] = '独立日历缺少市场范围证明: ' + ','.join(missing)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        result['reason'] = str(exc)
    return result


def build(config=None, cache_dir=None, start=None, end=None):
    cfg = config or load_config('historical_reference', strict=True)
    root = Path(cache_dir or resolve_cache_dir()).resolve()
    start, end = _day(start or cfg['coverage']['start']), _day(end or cfg['coverage'].get('end') or date.today().isoformat())
    if end < start:
        raise ValueError('参考覆盖结束日早于开始日')
    markets = cfg['required_markets']
    candidate_path = _path(root, cfg['candidate_file'], output=True)
    report_path = _path(root, cfg['report_file'], output=True)
    verified_path = _path(root, cfg['verified_census_file'], output=True)
    if len({candidate_path, report_path, verified_path}) != 3:
        raise ValueError('候选、审计与已核验全集输出路径必须独立')
    report = {'status': 'unverified', 'independent_of_prices': True,
              'updated_at': datetime.now().isoformat(timespec='seconds'),
              'requested_start': start, 'requested_end': end, 'required_markets': markets,
              'inputs': [], 'sources': [], 'gaps': [], 'market_counts': {},
              'evidence_sources': cfg.get('evidence_sources', [])}
    candidates = []
    active_markets, terminated_markets = set(), set()
    for setting in cfg['active_directories']:
        market = setting['market']
        try:
            data, evidence = _json(root, setting['file'])
            report['inputs'].append(evidence)
            if data.get('status') != 'success' or data.get('market') != market or _day(data['as_of']) < end:
                raise ValueError('活跃目录状态、市场或快照日期不足')
            sources = [_raw(root, source) for source in data['source']]
            if not sources or int(data['count']) != len(data['stocks']):
                raise ValueError('活跃目录缺少原件或总数不一致')
            report['sources'].extend(sources)
            rows = []
            for stock in data['stocks']:
                row = _security({'code': stock['std_code'], 'listed_date': stock['listed_date'],
                                 'source': stock['source']}, [market])
                row['basis'] = 'current_active_directory'
                rows.append(row)
            if len({row['code'] for row in rows}) != len(rows):
                raise ValueError('活跃目录含重复证券')
            candidates.extend(rows)
            active_markets.add(market)
            report['market_counts'].setdefault(market, {})['active'] = len(rows)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            report['gaps'].append(f'{market}活跃目录不可核验: {exc}')
    try:
        manifest, evidence = _json(root, cfg['termination_manifest'])
        report['inputs'].append(evidence)
        if manifest.get('status') != 'success' or manifest.get('independent_of_prices') is not True:
            raise ValueError('终止上市资料未成功独立获取')
        source_markets = {}
        for source in manifest['sources']:
            if source.get('status') != 'success':
                continue
            report['sources'].append(_raw(root, source))
            terminated_markets.add(source['market'])
            source_markets[source['source']] = source['market']
        path = _path(root, cfg['termination_file'])
        report['inputs'].append({'file': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
        with path.open(encoding='utf-8-sig', newline='') as handle:
            records = list(csv.DictReader(handle))
        if int(manifest['rows']) != len(records):
            raise ValueError('终止上市资料行数与采集清单不一致')
        for stock in records:
            if stock['security_type'] not in cfg['security_types']:
                continue
            if source_markets.get(stock['source']) != stock['market']:
                raise ValueError('终止上市证券未绑定已核验市场来源')
            row = _security({'code': stock['std_code'], 'listed_date': stock['上市日期'],
                             'delisted_date': stock['终止上市日期'], 'source': stock['source']}, markets)
            row['basis'] = 'exchange_termination_directory'
            candidates.append(row)
            counts = report['market_counts'].setdefault(stock['market'], {})
            counts['terminated'] = counts.get('terminated', 0) + 1
    except (OSError, ValueError, TypeError, KeyError) as exc:
        report['gaps'].append('终止上市资料不可核验: ' + str(exc))
    for market in sorted(set(markets) - active_markets):
        report['gaps'].append(market + '缺少完整当前活跃目录')
    for market in sorted(set(markets) - terminated_markets):
        report['gaps'].append(market + '缺少终止上市历史资料，不能按零退市处理')
    duplicates = sorted(code for code, count in Counter(row['code'] for row in candidates).items() if count > 1)
    if duplicates:
        report['gaps'].append('存在重复上市/证券身份区间冲突，需独立事件映射: ' + ','.join(duplicates))
    report['gaps'].extend(cfg.get('historical_limitations', []))
    report['gaps'].append('当前目录与退市目录未提供完整证券代码变更、转板及重新上市事件证明')
    report['calendar'] = audit_calendar(root, cfg, start, end, markets)
    report['candidate_count'] = len(candidates)
    report['candidate_file'] = str(candidate_path)
    atomic_json(Path(report['candidate_file']), {
        'status': 'unverified', 'independent_of_prices': True,
        'coverage_start': None, 'coverage_end': None, 'markets': sorted(active_markets | terminated_markets),
        'requested_start': start, 'requested_end': end,
        'sources': report['sources'], 'securities': sorted(candidates, key=lambda row: row['code']),
        'gaps': report['gaps'], 'note': '候选证据，不构成历史全集，不作为验收通过输入'})
    certified = cfg.get('independent_census_file')
    report['historical_universe'] = {'status': 'unverified', 'reason': '未提供独立完整历史事件全集'}
    if certified:
        try:
            data, evidence = _json(root, certified)
            report['inputs'].append(evidence)
            data = validate_census(data, root, start, end, markets)
            atomic_json(verified_path, data)
            report.update(status='verified' if report['calendar']['status'] == 'verified' else 'incomplete')
            report['historical_universe'] = {'status': 'verified', 'file': str(verified_path),
                                              'securities': len(data['securities'])}
        except (OSError, ValueError, TypeError, KeyError) as exc:
            report['historical_universe']['reason'] = str(exc)
    atomic_json(report_path, report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--start')
    parser.add_argument('--end')
    parser.add_argument('--cache-dir', type=Path)
    args = parser.parse_args(argv)
    root = Path(args.cache_dir or resolve_cache_dir())
    with process_lock(root / 'reference' / 'historical_reference.lock'):
        report = build(cache_dir=root, start=args.start, end=args.end)
    print(json.dumps({key: report[key] for key in ('status', 'candidate_count', 'market_counts',
                                                  'calendar', 'historical_universe', 'gaps')}, ensure_ascii=False))
    return 0 if report['status'] == 'verified' and report['calendar']['status'] == 'verified' else 2


if __name__ == '__main__':
    raise SystemExit(main())
