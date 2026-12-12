"""Bounded free statement download with genuine provider announcement dates.

Only finance_ts.db's dedicated financials_pit_free/financials_pit_downloads tables
are written. No quote database or legacy finance/quality table is touched.
NOTICE_DATE of RPT_DMSK_FN_INCOME is the latest version's notice, unlike the
original notice exposed by RPT_LICO_FN_CPD alongside newer revised values.
Missing original vintages remain a disclosed historical coverage limitation.
"""
import argparse
import concurrent.futures
import hashlib
import json
import math
import re
import sqlite3
import subprocess
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlencode, urlparse

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
from data.config import load_config, resolve_cache_dir


def settings():
    return load_config('financial_sources', strict=True)['eastmoney_income']


class PeriodRows(list):
    """Complete downloaded snapshot; unscorable records remain counted."""
    def __init__(self, rows, received_count, rejected):
        super().__init__(rows)
        self.received_count = received_count
        self.rejected = rejected


def periods_between(start, end):
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    return [f'{year}-{md}' for year in range(first.year, last.year + 1)
            for md in ('03-31', '06-30', '09-30', '12-31')
            if first.isoformat() <= f'{year}-{md}' <= last.isoformat()]


def required_periods(start, end, cfg=None):
    cfg = cfg or settings()
    first = date.fromisoformat(start)
    # A period ending on the final simulation day cannot have been published.
    last = date.fromisoformat(end)
    return [p for p in periods_between(f'{first.year-int(cfg["history_years_before_start"])}-01-01', end)
            if p < last.isoformat()]


def _iso(value):
    if not isinstance(value, str):
        raise ValueError('missing genuine provider date')
    return date.fromisoformat(value[:10]).isoformat()


def normalize(row, period, cfg=None):
    """Reject guessed dates and non-finite values; never infer an announcement."""
    cfg = cfg or settings()
    code = row.get('SECUCODE')
    if not isinstance(code, str) or not re.fullmatch(r'\d{6}\.(SH|SZ|BJ)', code):
        raise ValueError('invalid mainland security code')
    end, ann = _iso(row.get('REPORT_DATE')), _iso(row.get('NOTICE_DATE'))
    if end != period or not end < ann <= date.today().isoformat():
        raise ValueError('announcement must follow the requested report period and not be in the future')
    revenue = float(row.get('TOTAL_OPERATE_INCOME'))
    income = row.get('PARENT_NETPROFIT')
    income = None if income is None else float(income)
    if not math.isfinite(revenue) or (income is not None and not math.isfinite(income)):
        raise ValueError('non-finite financial statement')
    raw_hash = hashlib.sha256(json.dumps(row, sort_keys=True, separators=(',', ':'),
                                        ensure_ascii=False, allow_nan=False).encode()).hexdigest()
    return (code, end, ann, revenue, income, str(cfg['source']),
            str(row.get('REPORT_TYPE_CODE') or ''), str(cfg['revision_policy']), raw_hash)


def fetch_page(period, page, cfg, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('financial download total deadline exceeded')
    endpoint = str(cfg['endpoint'])
    parsed = urlparse(endpoint)
    if parsed.scheme != 'https' or parsed.hostname != 'datacenter-web.eastmoney.com':
        raise ValueError('financial endpoint must be the HTTPS Eastmoney data center')
    params = {'reportName': cfg['report_name'],
              'columns': 'SECUCODE,REPORT_DATE,NOTICE_DATE,TOTAL_OPERATE_INCOME,PARENT_NETPROFIT,REPORT_TYPE_CODE',
              'filter': f'(REPORT_DATE=\'{period}\')(SECURITY_TYPE_CODE="{cfg["security_type"]}")',
              'pageSize': int(cfg['page_size']), 'pageNumber': page,
              'sortColumns': 'SECUCODE', 'sortTypes': '1', 'source': 'WEB', 'client': 'WEB'}
    timeout = max(1, min(float(cfg['request_timeout_seconds']), remaining))
    command = ['curl', '--fail', '--silent', '--show-error', '--connect-timeout', str(timeout),
               '--max-time', str(timeout), '--max-filesize', str(int(cfg['max_response_bytes'])),
               endpoint + '?' + urlencode(params)]
    process = subprocess.run(command, shell=False, capture_output=True, timeout=timeout+2, check=False)
    if process.returncode:
        raise OSError('curl financial API failed: ' + process.stderr.decode(errors='replace')[:200])
    if len(process.stdout) > int(cfg['max_response_bytes']):
        raise ValueError('financial API response exceeds configured bound')
    payload = json.loads(process.stdout)
    result = payload.get('result')
    if payload.get('success') is not True or not isinstance(result, dict):
        raise ValueError('financial API rejected request: ' + str(payload.get('message')))
    return result


def fetch_period(period, cfg, deadline, page_fetcher=fetch_page):
    """Commit-ready only after all pages, stable counts and valid unique rows."""
    first = page_fetcher(period, 1, cfg, deadline)
    pages, expected = int(first['pages']), int(first['count'])
    if not 1 <= pages <= int(cfg['max_pages_per_period']) or expected < 1:
        raise ValueError('empty report or pagination exceeds configured bound')
    raw = list(first.get('data') or [])
    for page in range(2, pages + 1):
        result = page_fetcher(period, page, cfg, deadline)
        if int(result['pages']) != pages or int(result['count']) != expected:
            raise ValueError('financial pagination changed during download; retry entire period')
        raw.extend(result.get('data') or [])
    if len(raw) != expected:
        raise ValueError(f'incomplete financial period: expected {expected}, received {len(raw)}')
    rows, rejected = [], {}
    for row in raw:
        try:
            rows.append(normalize(row, period, cfg))
        except (ValueError, TypeError) as exc:
            reason = str(exc)
            rejected[reason] = rejected.get(reason, 0) + 1
    if len({(r[0], r[1], r[2]) for r in rows}) != len(rows):
        raise ValueError('duplicate security/report/notice in financial pagination')
    return PeriodRows(rows, len(raw), rejected)


def _schema(connection):
    connection.execute('''CREATE TABLE IF NOT EXISTS financials_pit_free (
        code TEXT NOT NULL, end_date TEXT NOT NULL, ann_date TEXT NOT NULL,
        total_revenue REAL NOT NULL, n_income REAL, source TEXT NOT NULL,
        report_type TEXT, revision_policy TEXT NOT NULL, payload_sha256 TEXT NOT NULL,
        downloaded_at TEXT NOT NULL,
        PRIMARY KEY(source,code,end_date,ann_date,payload_sha256))''')
    connection.execute('''CREATE TABLE IF NOT EXISTS financials_pit_downloads (
        source TEXT NOT NULL, period TEXT NOT NULL, status TEXT NOT NULL,
        row_count INTEGER NOT NULL, downloaded_at TEXT NOT NULL, error TEXT,
        received_count INTEGER, rejected_json TEXT,
        PRIMARY KEY(source,period))''')
    columns = {row[1] for row in connection.execute('PRAGMA table_info(financials_pit_downloads)')}
    for name, kind in [('received_count', 'INTEGER'), ('rejected_json', 'TEXT'),
                       ('members_json', 'TEXT'), ('members_sha256', 'TEXT')]:
        if name not in columns:
            connection.execute(f'ALTER TABLE financials_pit_downloads ADD COLUMN {name} {kind}')


def store_period(db_path, period, rows, cfg=None):
    cfg = cfg or settings()
    if not rows:
        raise ValueError('empty financial period cannot be marked complete')
    stamp = datetime.now(timezone.utc).isoformat()
    members = sorted([list(row[:5]) for row in rows], key=lambda row: tuple(row[:3]))
    members_json = json.dumps(members, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    members_hash = hashlib.sha256(members_json.encode()).hexdigest()
    with sqlite3.connect(db_path) as connection:
        _schema(connection)
        connection.executemany('''INSERT OR IGNORE INTO financials_pit_free
            (code,end_date,ann_date,total_revenue,n_income,source,report_type,revision_policy,payload_sha256,downloaded_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)''', [(*row, stamp) for row in rows])
        connection.execute('''INSERT OR REPLACE INTO financials_pit_downloads
            (source,period,status,row_count,downloaded_at,error,received_count,rejected_json,members_json,members_sha256)
            VALUES (?,?, 'complete', ?,?,NULL,?,?,?,?)''',
            (cfg['source'], period, len(rows), stamp, getattr(rows, 'received_count', len(rows)),
             json.dumps(getattr(rows, 'rejected', {}), ensure_ascii=False), members_json, members_hash))


def _validated_versions(records):
    """The same date, numeric and revision checks apply to every PIT source."""
    versions = {}
    for code, period, announced, revenue, income in records:
        if not isinstance(code, str) or not re.fullmatch(r'\d{6}\.(SH|SZ|BJ)', code):
            raise ValueError('PIT财报证券代码缺失或格式无效')
        period, announced = _iso(period), _iso(announced)
        if period[5:] not in ('03-31', '06-30', '09-30', '12-31') or not period < announced <= date.today().isoformat():
            raise ValueError('PIT财报存在缺失/伪公告日期或未来日期')
        if isinstance(revenue, bool) or isinstance(income, bool):
            raise ValueError('PIT财务值不能为布尔值')
        try:
            value = (float(revenue), None if income is None else float(income))
        except (TypeError, ValueError) as exc:
            raise ValueError('PIT财务值缺失或格式无效') from exc
        if not math.isfinite(value[0]) or value[1] is not None and not math.isfinite(value[1]):
            raise ValueError('PIT财务值非有限数')
        key = (code, period, announced)
        if key in versions and versions[key] != value:
            raise ValueError('同一财报公告日期含冲突版本，禁止任意挑选历史值')
        versions[key] = value
    return [(*key, *value) for key, value in sorted(versions.items())]


def _period_evidence(connection, table, source, records):
    """A nonempty quarter is not evidence of a complete provider batch."""
    if not re.fullmatch(r'[A-Za-z0-9_]+', table):
        raise ValueError('PIT完整批次表配置无效')
    present = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    if not present:
        return [], []
    columns = {row[1] for row in connection.execute('PRAGMA table_info(' + table + ')')}
    required = {'source', 'period', 'status', 'row_count', 'received_count', 'rejected_json',
                'members_json', 'members_sha256'}
    if not required.issubset(columns):
        return [], []
    actual = set(records)
    complete, coverage = [], []
    for period, count, received, rejected_json, members_json, members_hash in connection.execute(
            'SELECT period,row_count,received_count,rejected_json,members_json,members_sha256 FROM ' + table +
            " WHERE source=? AND status='complete' ORDER BY period", (source,)):
        # Legacy counts do not identify a provider batch. Require reacquisition,
        # retaining original records rather than inventing its missing members.
        if not members_json or not members_hash:
            continue
        try:
            rejected = json.loads(rejected_json or '{}')
            members = json.loads(members_json)
            if not isinstance(members, list):
                raise ValueError('PIT批次成员必须为列表')
            checked = _validated_versions(members)
            valid_counts = (isinstance(count, int) and not isinstance(count, bool) and count > 0
                            and isinstance(received, int) and not isinstance(received, bool)
                            and isinstance(rejected, dict)
                            and all(isinstance(n, int) and not isinstance(n, bool) and n >= 0 for n in rejected.values())
                            and received == count + sum(rejected.values())
                            and hashlib.sha256(members_json.encode()).hexdigest() == members_hash
                            and len(members) == len(checked) == count
                            and all(row[1] == _iso(period) and tuple(row) in actual for row in checked))
            if not valid_counts:
                raise ValueError('PIT完整批次数量与实际记录不一致')
        except (TypeError, ValueError) as exc:
            raise ValueError('PIT完整批次证据损坏：' + str(period)) from exc
        complete.append(_iso(period))
        coverage.append({'period': period, 'scorable_rows': count, 'received_rows': received,
                         'rejected_json': rejected_json, 'members_sha256': members_hash})
    return complete, coverage


def read_financials(cache_dir=None, start=None, end=None):
    """Read known notices. Free input requires complete whole-period downloads."""
    db = Path(cache_dir or resolve_cache_dir()) / 'finance_ts.db'
    if not db.exists():
        raise ValueError('PIT财报数据库不存在；请先运行有界财报下载')
    cfg = settings()
    with sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'financials_ts' in tables:
            rows = _validated_versions(connection.execute('SELECT code,end_date,ann_date,total_revenue,n_income FROM financials_ts').fetchall())
            if rows:
                native = load_config('financial_sources', strict=True)['native']
                complete, counts = _period_evidence(connection, native['manifest_table'], native['source'], rows)
                requested = set(required_periods(start, end, cfg)) if start and end else {row[1] for row in rows}
                missing = sorted(requested - set(complete))
                # Prefer a verifiable free batch over legacy native rows that
                # have no complete-period evidence; never silently certify them.
                use_free = bool(missing and 'financials_pit_free' in tables and 'financials_pit_downloads' in tables)
                if start and end:
                    if missing and not use_free:
                        raise ValueError('PIT原生财报整季完整批次证据缺失，禁止该窗口回测：' + ','.join(missing))
                if not use_free:
                    return rows, {'source': native['source'], 'revision_policy': native['revision_policy'],
                                  'complete_periods': complete, 'period_coverage': counts,
                                  'periods_verified': bool(complete) and not missing,
                                  'limitations': ['原生财报公告日与整季批次不代表原始历史版本覆盖，仍需独立核验'] +
                                      (['原生财报缺少整季完整批次证据，不能认证历史截面完整'] if missing else [])}
        if 'financials_pit_free' not in tables or 'financials_pit_downloads' not in tables:
            raise ValueError('PIT财报输入不可用；finance.db无公告日期，quality.pub_date禁止代替公告日期')
        records = _validated_versions(connection.execute('''SELECT code,end_date,ann_date,total_revenue,n_income
            FROM financials_pit_free WHERE source=? ORDER BY code,end_date,ann_date''', (cfg['source'],)).fetchall())
        complete, counts = _period_evidence(connection, 'financials_pit_downloads', cfg['source'], records)
        if start and end:
            missing = sorted(set(required_periods(start, end, cfg)) - set(complete))
            if missing:
                raise ValueError('PIT财报整季覆盖缺失，禁止该窗口回测：' + ','.join(missing))
    rows = records
    return rows, {'source': cfg['source'], 'revision_policy': cfg['revision_policy'],
                  'complete_periods': sorted(complete), 'period_coverage': counts, 'rows': len(rows),
                  'periods_verified': bool(complete),
                  'limitations': ['免费源保存最新修订版及其披露日，缺少被覆盖的原始历史版本；不倒灌为原公告日']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--start', required=True, help='first fiscal period, YYYY-MM-DD')
    parser.add_argument('--end', required=True, help='last fiscal period, YYYY-MM-DD')
    parser.add_argument('--db', type=Path, default=resolve_cache_dir() / 'finance_ts.db')
    parser.add_argument('--force', action='store_true', help='re-download completed periods without deleting old versions')
    args = parser.parse_args()
    cfg = settings()
    periods = periods_between(args.start, args.end)
    if not periods or len(periods) > int(cfg['max_periods']):
        parser.error('period range is empty or exceeds configured max_periods')
    done = set()
    if args.db.exists() and not args.force:
        with sqlite3.connect(args.db.resolve().as_uri() + '?mode=ro', uri=True) as connection:
            exists = connection.execute("SELECT 1 FROM sqlite_master WHERE name='financials_pit_downloads'").fetchone()
            if exists:
                columns = {r[1] for r in connection.execute('PRAGMA table_info(financials_pit_downloads)')}
                if {'members_json', 'members_sha256'}.issubset(columns):
                    done = {r[0] for r in connection.execute("SELECT period FROM financials_pit_downloads WHERE source=? "
                            "AND status='complete' AND members_json IS NOT NULL AND members_sha256 IS NOT NULL", (cfg['source'],))}
    todo = [period for period in periods if period not in done]
    deadline = time.monotonic() + float(cfg['total_timeout_seconds'])
    args.db.parent.mkdir(parents=True, exist_ok=True)
    failures = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=int(cfg['workers'])) as executor:
        tasks = {executor.submit(fetch_period, period, cfg, deadline): period for period in todo}
        for task in concurrent.futures.as_completed(tasks):
            period = tasks[task]
            try:
                rows = task.result()
                store_period(args.db, period, rows, cfg)
                print(json.dumps({'period': period, 'status': 'complete', 'rows': len(rows),
                                  'received': rows.received_count, 'rejected': rows.rejected}, ensure_ascii=False), flush=True)
            except Exception as exc:
                failures.append(period)
                print(json.dumps({'period': period, 'status': 'failed', 'error': str(exc)}, ensure_ascii=False), flush=True)
    print(json.dumps({'db': str(args.db), 'requested': len(periods), 'skipped': len(periods)-len(todo),
                      'completed': len(todo)-len(failures), 'failures': failures}, ensure_ascii=False), flush=True)
    return 2 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())
