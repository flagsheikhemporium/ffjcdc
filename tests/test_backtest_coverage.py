"""Independent coverage gates use synthetic reference files and prices only."""
import json
import sqlite3

import numpy as np
import pandas as pd
import pytest

from backtest.coverage import reference_coverage
from backtest.bt_report import evaluate_acceptance, load_archive
from data.config import load_config
from scripts.optimize_bar_index import optimize


def references(tmp_path):
    cfg = load_config('backtest')['coverage']
    calendar = tmp_path / cfg['calendar_file']
    calendar.parent.mkdir(parents=True, exist_ok=True)
    calendar.write_text(json.dumps({'status': 'success', 'independent_of_prices': True,
        'raw_sha256': 'synthetic-calendar', 'start_date': '2024-01-01', 'end_date': '2024-01-03',
        'markets': cfg['required_markets'], 'sessions': ['2024-01-02', '2024-01-03']}))
    census = tmp_path / cfg['historical_census_file']
    census.write_text(json.dumps({'status': 'verified', 'independent_of_prices': True,
        'coverage_start': '2024-01-01', 'coverage_end': '2024-01-03', 'markets': cfg['required_markets'],
        'sources': [{'source': 'synthetic-listing-events', 'raw_sha256': 'synthetic-census'}],
        'securities': [{'code': '600001.SH', 'listed_date': '2023-01-01', 'delisted_date': None},
                       {'code': '600002.SH', 'listed_date': '2023-01-01', 'delisted_date': '2024-01-03'}]}))
    return calendar, census


def test_independent_census_counts_listed_and_delisted_sessions(tmp_path):
    references(tmp_path)
    close = pd.DataFrame([[10., 10.], [10., np.nan]], index=['2024-01-02', '2024-01-03'],
                         columns=['600001.SH', '600002.SH'])
    result = reference_coverage({'close': close}, '2024-01-01', '2024-01-03', tmp_path)
    assert result['calendar']['status'] == result['historical_universe']['status'] == 'verified'
    assert result['historical_universe']['expected_security_sessions'] == 3
    assert result['historical_universe']['missing_security_sessions'] == 0
    result = reference_coverage({'close': close.drop(columns='600002.SH')}, '2024-01-01', '2024-01-03', tmp_path)
    assert result['historical_universe']['status'] == 'incomplete'
    assert result['historical_universe']['missing_security_sessions'] == 1


def test_current_directory_or_missing_dates_cannot_be_certified(tmp_path):
    calendar, census = references(tmp_path)
    close = pd.DataFrame(10., index=['2024-01-02'], columns=['600001.SH'])
    result = reference_coverage({'close': close}, '2024-01-01', '2024-01-03', tmp_path)
    assert result['calendar']['missing_sessions'] == ['2024-01-03']
    data = json.loads(census.read_text())
    data['securities'][0]['listed_date'] = None
    census.write_text(json.dumps(data))
    result = reference_coverage({'close': close}, '2024-01-01', '2024-01-03', tmp_path)
    assert result['historical_universe']['status'] == 'unverified'
    calendar.unlink()
    assert reference_coverage({'close': close}, '2024-01-01', '2024-01-03', tmp_path)['calendar']['status'] == 'unverified'


def test_prices_outside_the_dated_census_cannot_be_certified(tmp_path):
    references(tmp_path)
    close = pd.DataFrame([[10., 10., 10.], [10., 10., 10.]],
                         index=['2024-01-02', '2024-01-03'],
                         columns=['600001.SH', '600002.SH', '600003.SH'])
    result = reference_coverage({'close': close}, '2024-01-01', '2024-01-03', tmp_path)
    census = result['historical_universe']
    assert census['status'] == 'incomplete'
    assert census['missing_security_sessions'] == 0
    # Unknown symbol on two dates plus one symbol after its delisting.
    assert census['unexpected_security_sessions'] == 3
    assert census['by_year']['2024']['unexpected_security_sessions'] == 3


def test_execution_success_does_not_certify_unknown_data_coverage():
    returns = pd.Series(np.tile([.002, -.0001], 500), index=pd.bdate_range('2020-01-01', periods=1000))
    execution = {'version': 'verified-fixture', 'active_sessions': 1000, 'violations': [], 'warnings': []}
    result = evaluate_acceptance(returns, execution=execution)
    assert result['verdict'] == '观察'
    assert any('覆盖' in reason for reason in result['reasons'])
    coverage = {'reference': {'calendar': {'status': 'verified'}, 'historical_universe': {'status': 'verified'}},
                'by_year': [{'historical_st_coverage': 1., 'turn_coverage': 0.5}], 'requires_turnover': True,
                'financials': {'periods_verified': False}}
    result = evaluate_acceptance(returns, execution=execution, coverage=coverage)
    assert result['verdict'] == '观察'
    assert '换手率字段覆盖不足' in result['reasons']
    assert 'PIT财报整季完整性未核验' in result['reasons']


def test_v2_archive_is_downgraded_without_rewriting_it(tmp_path):
    path = tmp_path / 'legacy.json'
    path.write_text(json.dumps({'verdict': '有效', 'acceptance': {'version': 'acceptance-v2', 'verdict': '有效'},
                               'metrics': {'annual_return': .2}, 'returns': []}))
    before = path.read_bytes()
    result = load_archive(path)
    assert result['requires_rerun'] and result['verdict'] != '有效'
    assert result['acceptance']['version'] == 'acceptance-v3'
    assert path.read_bytes() == before


@pytest.mark.parametrize('value', [float('nan'), float('inf'), -0.1, 1.1, True, None, '1'])
def test_unknown_or_invalid_fraction_never_passes(value):
    returns = pd.Series(np.tile([.002, -.0001], 500), index=pd.bdate_range('2020-01-01', periods=1000))
    execution = {'version': 'verified-fixture', 'active_sessions': 1000, 'violations': [], 'warnings': []}
    coverage = {'reference': {'calendar': {'status': 'verified'}, 'historical_universe': {'status': 'verified'}},
                'by_year': [{'historical_st_coverage': value, 'turn_coverage': value}], 'requires_turnover': True}
    result = evaluate_acceptance(returns, execution=execution, coverage=coverage)
    assert result['verdict'] == '观察'
    assert {'历史ST字段覆盖不足', '换手率字段覆盖不足'}.issubset(result['reasons'])


def test_covering_index_changes_no_quote_rows(tmp_path, monkeypatch):
    import scripts.optimize_bar_index as module
    monkeypatch.setattr(module, 'BASE', tmp_path)
    path = tmp_path / 'bars.db'
    with sqlite3.connect(path) as connection:
        connection.execute('CREATE TABLE daily_bar(code TEXT,date TEXT,adjust TEXT,close REAL)')
        connection.execute("INSERT INTO daily_bar VALUES('600001.SH','2024-01-02','qfq',10.5)")
        before = connection.execute('SELECT * FROM daily_bar').fetchall()
    assert optimize(path)['status'] == 'created'
    result = optimize(path)
    assert result['status'] == 'already_present'
    assert any('COVERING INDEX' in line for line in result['query_plan'])
    with sqlite3.connect(path) as connection:
        assert connection.execute('SELECT * FROM daily_bar').fetchall() == before
