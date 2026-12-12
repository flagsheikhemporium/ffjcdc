# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Policy source tests use temporary DBs and synthetic CSV only."""
import json
import sqlite3
import subprocess
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlparse

import pytest

from factors.policy import epu_fetcher as policy

NOW = datetime(2026, 11, 3, 12)
CSV = b'observation_date,CHNMAINLANDEPU\n2026-07-01,10\n2026-08-01,20\n'


@pytest.fixture
def config(tmp_path):
    cfg = deepcopy(policy.settings())
    cfg.update(database=str(tmp_path / 'policy/epu.db'), report_file=str(tmp_path / 'status.json'),
               start_date='2026-07-01', minimum_rows=2, run_budget_s=5)
    return cfg


def report(config):
    return json.loads(Path(config['report_file']).read_text())


def test_failed_primary_uses_same_series_official_fallback(config):
    calls = []
    def download(url, timeout, cfg):
        calls.append((url, timeout))
        if urlparse(url).hostname == 'fred.stlouisfed.org':
            raise TimeoutError('synthetic primary timeout')
        return CSV.replace(b'CHNMAINLANDEPU\n', b'CHNMAINLANDEPU_20261102\n')
    rows = policy.load_fred(config, downloader=download, now=NOW)
    assert rows[-1] == ('2026-08', 20)
    result = report(config)
    assert result['status'] == 'fetched' and result['source'] == 'alfred_latest'
    assert result['refresh_completed'] is False
    assert 'synthetic primary timeout' in result['attempts'][0]['error']
    assert all('cosd=2026-07-01' in url for url, _ in calls)


def test_stored_cache_is_not_a_successful_offline_refresh(config):
    con = policy.init_db(config)
    con.execute("INSERT INTO epu_monthly(month,epu) VALUES('2026-08',20)")
    con.commit()
    def failure(*args):
        raise RuntimeError('TLS reset by peer')
    with pytest.raises(RuntimeError, match='TLS reset'):
        policy.sync(con, config, downloader=failure, now=NOW)
    assert con.execute('SELECT COUNT(*) FROM epu_monthly').fetchone()[0] == 1
    result = report(config)
    assert result['status'] == 'failed' and not result['refresh_completed']
    assert result['cached']['data_month'] == '2026-08'
    assert result['cached']['source_verified'] is False
    con.close()


def test_total_budget_bounds_retry_and_fallback(config, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(policy.time, 'monotonic', lambda: clock[0])
    cfg = {**config, 'attempts_per_source': 5, 'request_timeout_s': 15}
    calls = []
    def download(url, timeout, cfg):
        calls.append(timeout)
        clock[0] += timeout
        raise TimeoutError('budget consumed')
    with pytest.raises(RuntimeError, match='budget consumed'):
        policy._fetch(cfg, deadline=105, downloader=download, now=NOW, clock=lambda: clock[0])
    assert calls == [5]
    assert len(report(cfg)['attempts']) == 1


@pytest.mark.parametrize('payload', [
    b'<html>blocked</html>',
    CSV.replace(b'CHNMAINLANDEPU', b'WRONGSERIES'),
    CSV.replace(b',20', b',NaN'),
    CSV.replace(b',20', b',Infinity'),
    CSV.replace(b',20', b',-1'),
    CSV.replace(b'2026-08-01', b'2026-08-99'),
    CSV + b'2026-08-01,21\n',
    CSV.replace(b'2026-08-01', b'2027-01-01'),
])
def test_invalid_csv_never_succeeds(config, payload):
    with pytest.raises((ValueError, TypeError)):
        policy.parse_fred(payload, config, now=NOW)


def test_stale_or_partial_history_is_rejected(config):
    with pytest.raises(ValueError, match='过期'):
        policy.parse_fred(CSV, {**config, 'max_observation_lag_months': 2}, now=NOW)
    with pytest.raises(ValueError, match='历史起点缺失'):
        policy.parse_fred(CSV, {**config, 'start_date': '2026-06-01'}, now=NOW)
    with pytest.raises(ValueError, match='minimum_rows'):
        policy.parse_fred(CSV, {**config, 'minimum_rows': 3}, now=NOW)


def test_sync_preserves_hl_columns_and_records_verified_source(config):
    con = policy.init_db(config)
    con.execute("INSERT INTO epu_monthly(month,epu,epu_hl,epu_monetary) VALUES('2026-08',9,7,8)")
    con.commit()
    assert policy.sync(con, config, downloader=lambda *a: CSV, now=NOW) == 2
    assert con.execute("SELECT epu,epu_hl,epu_monetary FROM epu_monthly WHERE month='2026-08'").fetchone() == (20, 7, 8)
    con.close()
    result = policy.cache_status(config, now=NOW)
    assert result['source_verified'] and result['source'] == 'fred'
    assert result['data_month'] == '2026-08'
    assert report(config)['refresh_completed']


def test_failed_hl_stage_rolls_back_without_replacing_existing_data(config, monkeypatch):
    con = policy.init_db(config)
    con.execute("INSERT INTO epu_monthly(month,epu) VALUES('2026-08',9)")
    con.commit()
    monkeypatch.setattr(policy, 'load_hl', lambda *a, **k: {'2026-08': {'invalid_column': 2}})
    with pytest.raises(ValueError, match='H&L'):
        policy.sync(con, config, downloader=lambda *a: CSV, now=NOW)
    assert con.execute('SELECT month,epu FROM epu_monthly').fetchall() == [('2026-08', 9)]
    assert report(config)['status'] == 'failed'
    con.close()


def test_cache_inspection_never_creates_missing_database(config):
    assert not policy.cache_status(config)['exists']
    assert not Path(config['database']).parent.exists()


def test_transport_keeps_tls_verification_and_deadline(config, monkeypatch):
    calls = []
    monkeypatch.setattr(policy.shutil, 'which', lambda name: '/usr/bin/curl')
    def bounded(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0, stdout=CSV.decode(), stderr='')
    monkeypatch.setattr(policy, 'run_bounded', bounded)
    url = config['sources'][0]['url'].format(series_id=config['series_id'], start_date=config['start_date'])
    assert policy._download(url, 2, config) == CSV
    command, options = calls[0]
    assert options['timeout'] == 2 and '--max-time' in command
    assert '-k' not in command and '--insecure' not in command
    assert '--proto-redir' in command and '=https' in command
    with pytest.raises(ValueError, match='官方HTTPS'):
        policy._download('https://example.org/data.csv', 2, config)


def test_transfer_timeout_is_preserved_as_failure_evidence(config, monkeypatch):
    monkeypatch.setattr(policy.shutil, 'which', lambda name: '/usr/bin/curl')
    def timed_out(*a, **kw):
        raise subprocess.TimeoutExpired('curl', kw['timeout'])
    monkeypatch.setattr(policy, 'run_bounded', timed_out)
    with pytest.raises(RuntimeError, match='TimeoutExpired'):
        policy.load_fred(config, now=NOW)
    assert all('TimeoutExpired' in attempt['error'] for attempt in report(config)['attempts'])
