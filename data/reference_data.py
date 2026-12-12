# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Download independent exchange delisting lists and a bounded trade calendar.

No quote database is opened. All local data and provenance are written atomically
under resolve_cache_dir(); source registries/endpoints/policy live in YAML.
"""
import argparse
import copy
import csv
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import warnings
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlencode

BASE = Path(__file__).resolve().parent.parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from data.config import load_config, resolve_cache_dir
from data.pipeline_runtime import atomic_json, process_lock


def _atomic_bytes(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.pending-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _url(source):
    endpoint = source['endpoint']
    if not endpoint.startswith('https://'):
        raise ValueError('参考数据源必须使用HTTPS')
    return endpoint + ('?' + urlencode(source['params']) if source.get('params') else '')


def download(source, settings):
    """curl bounds every GET, avoiding unbounded SDK requests or proxy mutations."""
    if source.get('_raw_file'):
        return Path(source['_raw_file']).read_bytes()
    timeout = float(settings['timeout_s'])
    connect = float(settings['connect_timeout_s'])
    if timeout <= 0 or connect <= 0:
        raise ValueError('网络超时必须为正数')
    command = ['curl', '--fail', '--silent', '--show-error', '--location',
               '--cookie', '', '--max-redirs', str(settings['max_redirects']),
               '--connect-timeout', str(connect), '--max-time', str(timeout),
               '--user-agent', settings['user_agent']]
    if settings.get('direct'):
        command.extend(['--noproxy', '*'])
    for key, value in (source.get('headers') or {}).items():
        command.extend(['--header', f'{key}: {value}'])
    if source.get('method', 'GET') == 'POST':
        command.extend(['--request', 'POST'])
        for key, value in (source.get('form') or {}).items():
            command.extend(['--data-urlencode', f'{key}={value}'])
    command.append(_url(source))
    attempts = int(settings['attempts'])
    if attempts < 1:
        raise ValueError('网络尝试次数必须为正数')
    reason = ''
    for attempt in range(attempts):
        try:
            result = subprocess.run(command, capture_output=True, check=False, timeout=timeout + 2)
            if result.returncode == 0 and result.stdout:
                return result.stdout
            reason = result.stderr.decode('utf-8', errors='replace')[:300] or '返回空文件'
        except subprocess.TimeoutExpired:
            reason = '请求超过配置超时'
        if attempt + 1 < attempts:
            time.sleep(float(settings['retry_delay_s']))
    raise RuntimeError(f"{source['id']} 下载失败: {reason}")


def _date(raw, *, required=True):
    text = str(raw).strip()
    if text.lower() in {'', '-', 'none', 'nan', 'nat'}:
        if required:
            raise ValueError('缺少真实终止上市日期')
        return ''
    if re.fullmatch(r'\d{8}', text):
        return datetime.strptime(text, '%Y%m%d').date().isoformat()
    return date.fromisoformat(text[:10]).isoformat()


def parse_delisted(raw, source):
    """Use the exchange's market and DELIST_DATE, never infer from price rows."""
    expected = None
    if source['format'] == 'sse_json':
        payload = json.loads(raw)
        records = payload['result']
        expected = (payload.get('pageHelp') or {}).get('total')
    elif source['format'] == 'xlsx':
        import pandas as pd
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', UserWarning)
            records = pd.read_excel(io.BytesIO(raw), dtype=str).to_dict('records')
    else:
        raise ValueError('未知退市清单格式: ' + str(source['format']))
    if not records or expected is not None and len(records) != int(expected):
        raise ValueError(f"{source['id']} 清单为空或分页未下载完整")
    fields = source['fields']
    result = []
    for row in records:
        company_code = str(row.get(fields['code'], '')).strip()
        security = (source.get('security_types') or {}).get(str(row.get(fields.get('security_type'), '')))
        code_field = (source.get('code_by_security_type') or {}).get(security, fields['code'])
        raw_code = str(row.get(code_field, company_code)).strip()
        if not raw_code.isdigit() or len(raw_code) > 6:
            raise ValueError('来源证券代码格式错误: ' + raw_code)
        code = raw_code.zfill(6)
        raw_delist = str(row.get(fields['delisted'], '')).strip()
        raw_listed = str(row.get(fields['listed'], '')).strip()
        if not security:
            security = (source.get('security_type_by_prefix') or {}).get(code[0], source.get('default_security_type', 'unknown'))
        result.append({'code': code, 'std_code': f"{code}.{source['market']}",
                       'market': source['market'], 'security_type': security,
                       '公司简称': str(row.get(fields['name'], '')).strip(),
                       '上市日期': _date(raw_listed, required=False),
                       '终止上市日期': _date(raw_delist),
                       'source': source['id'], 'source_url': _url(source),
                       'source_raw_code': raw_code, 'source_raw_company_code': company_code,
                       'source_raw_list_date': raw_listed,
                       'source_raw_delist_date': raw_delist})
    return result


def parse_calendar(raw, source):
    if source['format'] != 'sina_compressed':
        raise ValueError('未知日历格式: ' + str(source['format']))
    # AKShare's decoder only; unlike its wrapper, preserve the raw source dates
    # and do not silently add dates absent from the downloaded provider calendar.
    import py_mini_racer
    from akshare.stock.cons import hk_js_decode
    text = raw.decode('utf-8')
    encoded = text.split('=', 1)[1].split(';', 1)[0].strip().strip('"')
    engine = py_mini_racer.MiniRacer()
    try:
        engine.eval(hk_js_decode)
        rows = engine.call('d', encoded)
    finally:
        engine.close()
    sessions = sorted({_date(row) for row in rows})
    if not sessions:
        raise ValueError('交易日历为空')
    return sessions


def _save_raw(cache_dir, source, raw):
    path = cache_dir / 'reference' / 'raw' / f"{source['id']}_{datetime.now():%Y%m%d_%H%M%S_%f}.bin"
    _atomic_bytes(path, raw)
    imported = Path(source['_raw_file']).resolve() if source.get('_raw_file') else None
    return {'source': source['id'], 'source_url': _url(source),
            'official_page': source.get('official_page'), 'documentation': source.get('documentation'),
            'request_method': source.get('method', 'GET'), 'request_form': source.get('form'),
            'raw_file': str(path), 'raw_sha256': hashlib.sha256(raw).hexdigest(),
            'acquisition': 'raw_file_import' if imported else 'https_get',
            'imported_from': str(imported) if imported else None,
            'source_file_mtime': datetime.fromtimestamp(imported.stat().st_mtime).isoformat(timespec='seconds') if imported else None,
            'saved_at': datetime.now().isoformat(timespec='seconds')}


def refresh_delisted(config=None, cache_dir=None, downloader=download):
    config = config or load_config('reference_data', strict=True)
    cache_dir = Path(cache_dir or resolve_cache_dir())
    settings = config['delisted']
    manifest = {'status': 'failed', 'independent_of_prices': True, 'sources': [],
                'expected_markets': settings['expected_markets'], 'full_market_coverage': False}
    rows = []
    for source in settings['sources']:
        if not source.get('enabled', True):
            continue
        entry = {'source': source['id'], 'market': source['market'], 'status': 'failed'}
        try:
            raw = downloader(source, config['download'])
            entry.update(_save_raw(cache_dir, source, raw))
            parsed = parse_delisted(raw, source)
            entry.update(status='success', rows=len(parsed),
                         first_delist_date=min(row['终止上市日期'] for row in parsed),
                         last_delist_date=max(row['终止上市日期'] for row in parsed))
            rows.extend(parsed)
        except Exception as exc:
            entry['reason'] = str(exc)
        manifest['sources'].append(entry)
    success = manifest['sources'] and all(item['status'] == 'success' for item in manifest['sources'])
    covered = sorted({item['market'] for item in manifest['sources'] if item['status'] == 'success'})
    manifest.update(covered_markets=covered,
                    missing_markets=sorted(set(settings['expected_markets']) - set(covered)))
    if success and rows:
        unique = {(row['market'], row['code']): row for row in rows}
        if len(unique) != len(rows):
            raise ValueError('官方退市清单存在重复证券，拒绝覆盖')
        rows = sorted(rows, key=lambda row: (row['market'], row['code']))
        stream = io.StringIO(newline='')
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
        path = cache_dir / settings['output_file']
        _atomic_bytes(path, stream.getvalue().encode('utf-8-sig'))
        manifest.update(status='success', output_file=str(path), rows=len(rows),
                        full_market_coverage=not manifest['missing_markets'],
                        first_delist_date=min(row['终止上市日期'] for row in rows),
                        last_delist_date=max(row['终止上市日期'] for row in rows),
                        note='来源所列终止上市证券；市场缺口显式保留，不认证全市场名单完整')
    else:
        manifest['reason'] = '某来源失败或无真实日期，保留原有合并名单'
    atomic_json(cache_dir / settings['manifest_file'], manifest)
    return manifest


def refresh_calendar(config=None, cache_dir=None, downloader=download, today=None):
    config = config or load_config('reference_data', strict=True)
    cache_dir = Path(cache_dir or resolve_cache_dir())
    settings = config['calendar']
    source = settings['source']
    manifest = {'status': 'failed', 'source': source['id'], 'independent_of_prices': True}
    try:
        raw = downloader(source, config['download'])
        manifest.update(_save_raw(cache_dir, source, raw))
        sessions = parse_calendar(raw, source)
        end = _date(settings.get('required_end') or (today or date.today()).isoformat())
        start = _date(settings['required_start'])
        manifest.update(start_date=sessions[0], end_date=sessions[-1], session_count=len(sessions),
                        required_start=start, required_end=end, markets=source.get('markets', []),
                        known_missing_sessions=source.get('known_missing_sessions', []))
        if sessions[0] > start or sessions[-1] < end:
            raise ValueError('来源真实日历范围未覆盖所需起止日期，保留旧日历')
        if any(start <= day <= end and day not in sessions for day in source.get('known_missing_sessions', [])):
            raise ValueError('所需日历区间存在上游已知缺失日期，保留旧日历')
        path = cache_dir / settings['output_file']
        atomic_json(path, {**manifest, 'status': 'success', 'sessions': sessions,
                           'coverage_basis': 'downloaded_source_sessions',
                           'note': '只在真实首末日期内有效；未由现存行情推断开市日'})
        manifest.update(status='success', output_file=str(path))
    except Exception as exc:
        manifest['reason'] = str(exc)
    atomic_json(cache_dir / settings['manifest_file'], manifest)
    return manifest


def parse_active_page(raw, source):
    if source['format'] == 'bse_jsonp':
        text = raw.decode('utf-8')
        payload = json.loads(text[text.index('['):text.rindex(']') + 1])[0]
        return payload['content'], int(payload['totalPages']), int(payload['totalElements'])
    if source['format'] == 'sse_json':
        payload = json.loads(raw)
        pagination = payload['pageHelp']
        return payload['result'], int(pagination['pageCount']), int(pagination['total'])
    if source['format'] == 'xlsx':
        import pandas as pd
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', UserWarning)
            rows = pd.read_excel(io.BytesIO(raw), dtype=str).to_dict('records')
        return rows, 1, len(rows)
    raise ValueError('未知活跃清单格式')


def refresh_universe_candidates(source, config, cache_dir, downloader=download):
    """Preserve an official candidate feed without claiming directory coverage."""
    entry = {'source': source['id'], 'market': source['market'], 'status': 'failed', 'coverage_verified': False}
    try:
        raw = downloader(source, config['download'])
        entry.update(_save_raw(cache_dir, source, raw))
        if source['format'] != 'sse_suggestions':
            raise ValueError('未知候选清单备源格式')
        text = raw.decode('utf-8')
        source_date = datetime.strptime(re.search(r'staticDate=(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})', text)[1],
                                        '%Y-%m-%d %H:%M:%S')
        pairs = re.findall(r'_t\.push\(\{val:"(\d{6})",val2:("(?:[^"\\]|\\.)*"),val3:', text)
        stocks = [{'code': code, 'std_code': f"{code}.{source['market']}", 'market': source['market'],
                   'name': json.loads(name), 'listed_date': None, 'source': source['id']}
                  for code, name in pairs if code.startswith(tuple(source['code_prefixes']))]
        if not stocks or len(stocks) != len({row['code'] for row in stocks}) or source_date.date() > date.today():
            raise ValueError('候选备源为空、重复或包含未来日期')
        path = cache_dir / 'reference' / f"active_universe_{source['market']}_candidates.json"
        entry.update(status='available_unverified', as_of=source_date.date().isoformat(),
                     source_updated_at=source_date.isoformat(timespec='seconds'),
                     count=len(stocks), output_file=str(path),
                     note='官方搜索建议候选集合；缺少全量目录计数和上市日期，未认证完整活跃目录')
        atomic_json(path, {**entry, 'updated_at': datetime.now().isoformat(timespec='seconds'),
                           'codes': sorted(row['std_code'] for row in stocks), 'stocks': stocks})
    except Exception as exc:
        entry['reason'] = str(exc)
    return entry


def refresh_universe(config=None, cache_dir=None, downloader=download):
    config = config or load_config('reference_data', strict=True)
    cache_dir = Path(cache_dir or resolve_cache_dir())
    settings = config['universe']
    manifest = {'status': 'failed', 'sources': [], 'expected_markets': settings['expected_markets'],
                'independent_of_prices': True, 'full_market_coverage': False}
    stocks = []
    for source in settings['sources']:
        if not source.get('enabled', True):
            continue
        source = copy.deepcopy(source)
        defaults = (settings.get('pagination_defaults') or {}).get(source['format'], {})
        source['params'] = {**(defaults.get('params') or {}), **(source.get('params') or {})}
        source['pagination'] = {**(defaults.get('pagination') or {}), **(source.get('pagination') or {})}
        entry = {'source': source['id'], 'market': source['market'], 'status': 'failed', 'pages': []}
        try:
            raw = downloader(source, config['download'])
            entry['pages'].append(_save_raw(cache_dir, source, raw))
            records, pages, total = parse_active_page(raw, source)
            pagination = source.get('pagination') or {}
            if pages < 1 or pages > int(pagination.get('max_pages', 1)):
                raise ValueError('清单页数超出配置限制')
            for offset in range(1, pages):
                following = copy.deepcopy(source)
                if following.get('_raw_file'):
                    raise ValueError('单页原文件不足以导入多页清单')
                container = 'form' if source.get('method') == 'POST' else 'params'
                next_page = int(pagination['start']) + offset
                following[container][pagination['parameter']] = next_page
                for parameter in pagination.get('synchronized_parameters', []):
                    following[container][parameter] = next_page
                raw = downloader(following, config['download'])
                entry['pages'].append(_save_raw(cache_dir, following, raw))
                rows, page_count, expected = parse_active_page(raw, following)
                if page_count != pages or expected != total:
                    raise ValueError('抓取期间官方清单数量改变，请重试')
                records.extend(rows)
            fields = source['fields']
            parsed = []
            for row in records:
                raw_code = str(row.get(fields['code'], '')).strip()
                if not raw_code.isdigit() or len(raw_code) > 6:
                    raise ValueError('活跃证券代码无效: ' + raw_code)
                code = raw_code.zfill(6)
                parsed.append({'code': code, 'std_code': f"{code}.{source['market']}",
                               'market': source['market'], 'name': str(row.get(fields['name'], '')).strip(),
                               'listed_date': _date(row.get(fields['listed']), required=False),
                               'source_data_date': _date(row.get(fields.get('source_date')), required=False),
                               'source': source['id']})
            if not parsed or len(parsed) != total or len({row['std_code'] for row in parsed}) != total:
                raise ValueError('活跃清单为空、重复或分页不完整')
            updated = datetime.now().isoformat(timespec='seconds')
            first_page = entry['pages'][0]
            source_as_of = (first_page.get('source_file_mtime') or first_page['saved_at'])[:10]
            market_path = cache_dir / 'reference' / f"active_universe_{source['market']}.json"
            atomic_json(market_path, {'status': 'success', 'market': source['market'], 'as_of': source_as_of,
                                     'updated_at': updated, 'codes': sorted(row['std_code'] for row in parsed),
                                     'stocks': parsed, 'count': total, 'source': entry['pages']})
            entry.update(status='success', rows=total, page_count=pages, output_file=str(market_path), as_of=source_as_of)
            stocks.extend(parsed)
        except Exception as exc:
            entry['reason'] = str(exc)
        manifest['sources'].append(entry)
    covered = sorted({entry['market'] for entry in manifest['sources'] if entry['status'] == 'success'})
    manifest.update(covered_markets=covered, missing_markets=sorted(set(settings['expected_markets']) - set(covered)),
                    market_counts={market: sum(row['market'] == market for row in stocks) for market in covered},
                    updated_at=datetime.now().isoformat(timespec='seconds'),
                    as_of=min((entry['as_of'] for entry in manifest['sources'] if entry['status'] == 'success'), default=None))
    manifest['full_market_coverage'] = not manifest['missing_markets']
    if manifest['full_market_coverage'] and stocks:
        path = cache_dir / settings['output_file']
        manifest.update(status='success', output_file=str(path), count=len(stocks))
        atomic_json(path, {**manifest, 'codes': sorted(row['std_code'] for row in stocks),
                           'stocks': sorted(stocks, key=lambda row: row['std_code'])})
    else:
        manifest['reason'] = '合并清单市场覆盖不完整；已成功市场独立原子落盘，保留旧合并清单'
    manifest['fallbacks'] = [refresh_universe_candidates(source, config, cache_dir, downloader)
                             for source in settings.get('fallback_sources', [])
                             if source['market'] in manifest['missing_markets']]
    atomic_json(cache_dir / settings['manifest_file'], manifest)
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kind', choices=['all', 'delisted', 'calendar', 'universe'], default='all')
    parser.add_argument('--cache-dir', type=Path)
    parser.add_argument('--raw-source', action='append', default=[], metavar='SOURCE_ID=FILE',
                        help='导入自行从对应官方URL下载的原始文件；manifest明确记为raw_file_import')
    args = parser.parse_args(argv)
    config = load_config('reference_data', strict=True)
    sources = {source['id']: source for source in config['delisted']['sources']}
    sources[config['calendar']['source']['id']] = config['calendar']['source']
    sources.update({source['id']: source for source in config['universe']['sources']})
    sources.update({source['id']: source for source in config['universe'].get('fallback_sources', [])})
    for specification in args.raw_source:
        identity, separator, filename = specification.partition('=')
        if not separator or identity not in sources or not Path(filename).is_file():
            parser.error('raw-source必须为配置中的SOURCE_ID=存在的文件')
        sources[identity]['_raw_file'] = str(Path(filename).resolve())
    cache_dir = args.cache_dir or resolve_cache_dir()
    with process_lock(cache_dir / 'reference' / 'refresh.lock'):
        results = {}
        if args.kind in {'all', 'delisted'}:
            results['delisted'] = refresh_delisted(config, cache_dir=cache_dir)
        if args.kind in {'all', 'calendar'}:
            results['calendar'] = refresh_calendar(config, cache_dir=cache_dir)
        if args.kind in {'all', 'universe'}:
            results['universe'] = refresh_universe(config, cache_dir=cache_dir)
    print(json.dumps(results, ensure_ascii=False))
    return 0 if all(result['status'] == 'success' for result in results.values()) else 1


if __name__ == '__main__':
    raise SystemExit(main())
