# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Bounded official FRED/ALFRED EPU refresh with explicit provenance.

--probe downloads/validates only; --check reads the existing cache only.
Default CLI and sync(connection) update the policy DB only after a valid fetch.
Historical H&L files are comparison columns, never an offline FRED refresh.
"""
import argparse
import csv
import hashlib
import io
import json
import math
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

BASE = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(BASE))
from data.automation_runtime import run_bounded
from data.config import load_config, resolve_cache_dir
from data.pipeline_runtime import atomic_json


def settings():
    cfg = load_config('policy_sources', strict=True)
    for key in ['run_budget_s', 'request_timeout_s', 'connect_timeout_s', 'attempts_per_source',
                'max_download_bytes', 'minimum_rows', 'max_local_file_bytes']:
        if isinstance(cfg[key], bool) or not math.isfinite(float(cfg[key])) or float(cfg[key]) <= 0:
            raise ValueError(f'policy_sources.{key}必须为正数')
    if cfg['proxy_mode'] not in {'environment', 'direct'}:
        raise ValueError('proxy_mode必须为environment或direct')
    if int(cfg['max_observation_lag_months']) < 0:
        raise ValueError('max_observation_lag_months不能为负数')
    return cfg


def _db_path(cfg):
    path = Path(cfg['database']).expanduser()
    return path if path.is_absolute() else resolve_cache_dir() / path


# Compatibility exports; operational functions re-read config on each call.
DB_PATH = _db_path(settings())
POLICY_DIR = DB_PATH.parent


def _remaining(deadline, clock=time.monotonic):
    remaining = deadline - clock()
    if remaining <= 0:
        raise TimeoutError('政策刷新总预算已耗尽')
    return remaining


def _signature(rows):
    return hashlib.sha256(json.dumps(rows, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _connection_status(con, cfg, now):
    rows = con.execute('SELECT month,epu FROM epu_monthly WHERE epu IS NOT NULL ORDER BY month').fetchall()
    result = {'exists': True, 'rows': len(rows), 'data_month': rows[-1][0] if rows else None,
              'first_month': rows[0][0] if rows else None, 'signature': _signature(rows), 'source_verified': False}
    if rows:
        month = datetime.strptime(rows[-1][0], '%Y-%m')
        lag = (now.year - month.year) * 12 + now.month - month.month
        result.update(observation_lag_months=lag, within_calendar_lag_limit=0 <= lag <= int(cfg['max_observation_lag_months']))
    return result


def _previous(cfg):
    try:
        data = json.loads((BASE / cfg['report_file']).read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def cache_status(config=None, *, now=None):
    cfg, now = config or settings(), now or datetime.now()
    path = _db_path(cfg)
    result = {'exists': path.is_file(), 'path': str(path), 'source_verified': False}
    if not result['exists']:
        return result
    try:
        with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=3) as con:
            result.update(_connection_status(con, cfg, now))
        last = _previous(cfg).get('last_successful_sync') or {}
        if last.get('signature') == result['signature'] and last.get('series_id') == cfg['series_id'] and last.get('database') == str(path.resolve()):
            result.update(source_verified=True, source=last['source'], verified_at=last['synced_at'])
    except Exception as exc:
        result['error'] = f'{type(exc).__name__}: {exc}'
    return result


def _save(report, cfg):
    previous = _previous(cfg)
    for key in ['last_successful_download', 'last_successful_sync']:
        if key not in report and previous.get(key):
            report[key] = previous[key]
    atomic_json(BASE / cfg['report_file'], report)


def _download(url, timeout, config=None):
    """curl's transfer deadline plus an OS-owned process group bound the request.

    TLS verification remains enabled. Neither transport nor redirects may use
    plaintext HTTP. Retrying is owned by _fetch, not hidden inside the client.
    """
    cfg = config or settings()
    parsed = urlparse(url)
    if parsed.scheme != 'https' or parsed.hostname not in cfg['allowed_hosts'] or parsed.username or parsed.password:
        raise ValueError('政策源必须为配置允许的官方HTTPS地址')
    curl = shutil.which('curl')
    if not curl:
        raise RuntimeError('curl不可用；请安装curl后重试，旧缓存不算刷新成功')
    command = [curl, '--fail', '--location', '--max-redirs', '3', '--silent', '--show-error',
               '--proto', '=https', '--proto-redir', '=https', '--connect-timeout', str(min(float(cfg['connect_timeout_s']), timeout)),
               '--max-time', str(timeout), '--max-filesize', str(int(cfg['max_download_bytes']))]
    if cfg['proxy_mode'] == 'direct':
        command += ['--noproxy', '*']
    child = run_bounded([*command, url], timeout=timeout, cwd=str(BASE))
    if child.returncode:
        raise RuntimeError(f'curl exit={child.returncode}: {child.stderr.strip()[:600]}')
    data = child.stdout.encode('utf-8')
    if len(data) > int(cfg['max_download_bytes']):
        raise ValueError('政策CSV超过配置大小上限')
    return data


def parse_fred(data, cfg, *, now=None):
    now = now or datetime.now()
    reader = csv.DictReader(io.StringIO(data.decode('utf-8-sig')))
    headers = reader.fieldnames or []
    dates = [name for name in cfg['date_columns'] if name in headers]
    columns = [name for name in headers if re.fullmatch(re.escape(cfg['series_id']) + r'(?:_\d{8})?', name)]
    if len(dates) != 1 or len(columns) != 1 or len(headers) != 2:
        raise ValueError('CSV表头不匹配指定FRED序列；拒绝HTML、其他序列或多序列响应')
    rows, missing = {}, 0
    for row in reader:
        date = datetime.strptime(row[dates[0]], '%Y-%m-%d')
        if date.day != 1:
            raise ValueError('月度EPU日期必须为月初观测日期')
        raw = row[columns[0]]
        if raw in {'', '.'}:
            missing += 1
            continue
        value = float(raw)
        if not math.isfinite(value) or value < float(cfg['minimum_value']):
            raise ValueError('EPU包含非有限值或超出配置范围的值')
        month = date.strftime('%Y-%m')
        if month in rows and rows[month] != value:
            raise ValueError('同一观测月存在冲突数据')
        rows[month] = value
    values = sorted(rows.items())
    if len(values) < int(cfg['minimum_rows']):
        raise ValueError(f'有效观测仅{len(values)}行，低于minimum_rows')
    if values[0][0] > str(cfg['start_date'])[:7]:
        raise ValueError('历史起点缺失，拒绝用局部窗口冒充全量')
    last = datetime.strptime(values[-1][0], '%Y-%m')
    lag = (now.year - last.year) * 12 + now.month - last.month
    if not 0 <= lag <= int(cfg['max_observation_lag_months']):
        raise ValueError(f'观测月份异常或过期: {values[-1][0]}，月差{lag}')
    return values, {'data_month': values[-1][0], 'first_month': values[0][0], 'rows': len(values),
                    'missing_value_rows': missing, 'observation_lag_months': lag,
                    'column': columns[0], 'signature': _signature(values)}


def _fetch(cfg, *, deadline, downloader=None, now=None, clock=time.monotonic):
    now = now or datetime.now()
    download = downloader or _download
    report = {'updated_at': now.isoformat(timespec='seconds'), 'series_id': cfg['series_id'],
              'status': 'failed', 'attempts': [], 'cached': cache_status(cfg, now=now), 'refresh_completed': False}
    for source in cfg['sources']:
        if not source.get('enabled', True):
            continue
        url = source['url'].format(series_id=cfg['series_id'], start_date=cfg['start_date'])
        for _ in range(int(cfg['attempts_per_source'])):
            started = clock()
            attempt = {'source': source['id'], 'url': url}
            try:
                timeout = min(float(cfg['request_timeout_s']), _remaining(deadline, clock))
                rows, metadata = parse_fred(download(url, timeout, cfg), cfg, now=now)
                _remaining(deadline, clock)
                attempt.update(status='success', duration_seconds=round(clock() - started, 3))
                report['attempts'].append(attempt)
                report.update(metadata, status='fetched', source=source['id'], url=url,
                              evidence_url=source['evidence_url'].format(series_id=cfg['series_id']))
                report['last_successful_download'] = {**metadata, 'source': source['id'], 'downloaded_at': report['updated_at'], 'series_id': cfg['series_id']}
                return rows, report
            except Exception as exc:
                attempt.update(status='failed', error=f'{type(exc).__name__}: {exc}'[:900], duration_seconds=round(clock() - started, 3))
                report['attempts'].append(attempt)
            if clock() >= deadline:
                break
        if clock() >= deadline:
            break
    report['reason'] = ' | '.join(f"{item['source']}: {item['error']}" for item in report['attempts']) or '没有启用政策源'
    _save(report, cfg)
    raise RuntimeError(report['reason'])


def load_fred(config=None, *, downloader=None, now=None):
    cfg = config or settings()
    rows, report = _fetch(cfg, deadline=time.monotonic() + float(cfg['run_budget_s']), downloader=downloader, now=now)
    _save(report, cfg)
    return rows


def _read_hl(cfg):
    import pandas as pd
    out = {}
    for item in cfg['hl_files']:
        path = _db_path(cfg).parent / item['filename']
        if not path.is_file():
            continue
        if path.stat().st_size > int(cfg['max_local_file_bytes']):
            raise ValueError('H&L对照文件超出配置大小上限')
        for _, row in pd.read_excel(path).iterrows():
            date = pd.Timestamp(row[item['date_column']]).strftime('%Y-%m')
            for source, target in item['columns'].items():
                if target not in {'epu_hl', 'epu_fiscal', 'epu_monetary', 'epu_trade', 'epu_exr'}:
                    raise ValueError('H&L映射包含不支持的数据库列')
                value = row.get(source)
                if pd.notna(value):
                    value = float(value)
                    if not math.isfinite(value):
                        raise ValueError('H&L包含非有限值')
                    out.setdefault(date, {})[target] = value
    return out


def load_hl(config=None, *, deadline=None):
    cfg = config or settings()
    if not any((_db_path(cfg).parent / item['filename']).is_file() for item in cfg['hl_files']):
        return {}
    deadline = deadline or time.monotonic() + float(cfg['run_budget_s'])
    child = run_bounded([sys.executable, '-X', 'utf8', str(Path(__file__).resolve()), '--hl-json'],
                        timeout=_remaining(deadline), cwd=str(BASE))
    if child.returncode:
        raise RuntimeError(f'H&L解析失败: {child.stderr[-600:]}')
    return json.loads(child.stdout)


def init_db(config=None):
    path = _db_path(config or settings())
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.execute('''CREATE TABLE IF NOT EXISTS epu_monthly (
        month TEXT PRIMARY KEY, epu REAL, epu_hl REAL,
        epu_fiscal REAL, epu_monetary REAL, epu_trade REAL, epu_exr REAL)''')
    con.commit()
    return con


def sync(con, config=None, *, downloader=None, now=None):
    cfg, now = config or settings(), now or datetime.now()
    deadline = time.monotonic() + float(cfg['run_budget_s'])
    rows, report = _fetch(cfg, deadline=deadline, downloader=downloader, now=now)
    try:
        hl = load_hl(cfg, deadline=deadline)
        _remaining(deadline)
        # A short read/write transaction starts after network and file parsing.
        # Updating FRED never erases existing H&L columns (REPLACE did erase them).
        con.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        with con:
            con.executemany('INSERT INTO epu_monthly(month,epu) VALUES(?,?) ON CONFLICT(month) DO UPDATE SET epu=excluded.epu', rows)
            for month, record in hl.items():
                _remaining(deadline)
                for column, value in record.items():
                    if column not in {'epu_hl', 'epu_fiscal', 'epu_monetary', 'epu_trade', 'epu_exr'}:
                        raise ValueError('不支持的H&L列')
                    con.execute(f'UPDATE epu_monthly SET {column}=? WHERE month=?', (value, month))
            _remaining(deadline)
        report.update(status='success', refresh_completed=True, synced_at=datetime.now().isoformat(timespec='seconds'))
        report['last_successful_sync'] = {'source': report['source'], 'series_id': cfg['series_id'],
                                         'signature': report['signature'], 'data_month': report['data_month'],
                                         'synced_at': report['synced_at'], 'database': str(_db_path(cfg).resolve())}
        report['cached'] = _connection_status(con, cfg, now)
        _save(report, cfg)
        return len(rows)
    except Exception as exc:
        report.update(status='failed', refresh_completed=False, reason=f'{type(exc).__name__}: {exc}')
        _save(report, cfg)
        raise
    finally:
        con.set_progress_handler(None, 0)


def check():
    print(json.dumps(cache_status(), ensure_ascii=False, indent=2))


def status():
    """Read the current cache and acquisition evidence without network access."""
    cfg = settings()
    return {'series_id': cfg['series_id'], 'cache': cache_status(cfg), 'last_refresh': _previous(cfg)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--check', action='store_true')
    group.add_argument('--probe', action='store_true', help='仅联网验证并写来源状态，不更新数据库')
    group.add_argument('--hl-json', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.check:
        check()
    elif args.hl_json:
        print(json.dumps(_read_hl(settings()), allow_nan=False))
    elif args.probe:
        load_fred()
        print(json.dumps(_previous(settings()), ensure_ascii=False))
    else:
        con = init_db()
        try:
            print(f'EPU入库完成: {sync(con)}条')
        finally:
            con.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
