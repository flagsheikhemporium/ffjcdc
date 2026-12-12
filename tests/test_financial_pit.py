import sqlite3
import time

import pytest

from data.fetch_financial_pit import fetch_period, normalize, read_financials, required_periods, settings, store_period


def sample(**overrides):
    return {'SECUCODE': '600000.SH', 'REPORT_DATE': '2020-12-31 00:00:00',
            'NOTICE_DATE': '2022-03-10 00:00:00', 'TOTAL_OPERATE_INCOME': 100.0,
            'PARENT_NETPROFIT': 10.0, 'REPORT_TYPE_CODE': '001', **overrides}


def test_financial_notice_is_genuine_version_date():
    row = normalize(sample(), '2020-12-31')
    assert row[1:3] == ('2020-12-31', '2022-03-10')
    for bad in (None, '2020-12-31', '2020-01-01'):
        with pytest.raises(ValueError):
            normalize(sample(NOTICE_DATE=bad), '2020-12-31')
    with pytest.raises((ValueError, TypeError)):
        normalize(sample(TOTAL_OPERATE_INCOME=float('nan')), '2020-12-31')


def test_financial_incomplete_pagination_is_not_committed(tmp_path):
    def missing(period, page, cfg, deadline):
        return {'pages': 2, 'count': 3, 'data': [sample()] if page == 1 else []}
    with pytest.raises(ValueError, match='incomplete'):
        fetch_period('2020-12-31', settings(), time.monotonic()+20, missing)
    assert not (tmp_path / 'finance_ts.db').exists()


def test_financial_store_dedicated_tables_preserves_source_and_versions(tmp_path):
    db = tmp_path / 'finance_ts.db'
    original = normalize(sample(NOTICE_DATE='2021-03-10'), '2020-12-31')
    revised = normalize(sample(TOTAL_OPERATE_INCOME=110), '2020-12-31')
    store_period(db, '2020-12-31', [original])
    store_period(db, '2020-12-31', [revised])
    rows, audit = read_financials(tmp_path)
    assert len(rows) == 2
    assert {r[2] for r in rows} == {'2021-03-10', '2022-03-10'}
    assert audit['source'] == settings()['source']
    with sqlite3.connect(db) as connection:
        assert {r[0] for r in connection.execute('SELECT name FROM sqlite_master WHERE type="table"')} == {
            'financials_pit_free', 'financials_pit_downloads'}
    with pytest.raises(ValueError, match='覆盖缺失'):
        read_financials(tmp_path, '2021-01-01', '2021-12-31')


def test_financial_conflicting_same_notice_is_rejected(tmp_path):
    db = tmp_path / 'finance_ts.db'
    rows = [normalize(sample(), '2020-12-31'), normalize(sample(TOTAL_OPERATE_INCOME=999), '2020-12-31')]
    store_period(db, '2020-12-31', rows)
    with pytest.raises(ValueError, match='冲突版本'):
        read_financials(tmp_path)


def test_required_financial_periods_include_yoy_history_without_future_quarter():
    periods = required_periods('2021-01-01', '2025-12-31')
    assert periods[0] == '2019-03-31'
    assert periods[-1] == '2025-09-30'
    assert len(periods) == 27


def test_missing_financial_values_are_excluded_but_coverage_counted(tmp_path):
    def mixed(period, page, cfg, deadline):
        return {'pages': 1, 'count': 2, 'data': [sample(), sample(SECUCODE='600001.SH', TOTAL_OPERATE_INCOME=None)]}
    rows = fetch_period('2020-12-31', settings(), time.monotonic()+20, mixed)
    assert len(rows) == 1 and rows.received_count == 2 and sum(rows.rejected.values()) == 1
    store_period(tmp_path / 'finance_ts.db', '2020-12-31', rows)
    _, audit = read_financials(tmp_path)
    assert audit['period_coverage'][0]['received_rows'] == 2
    assert audit['period_coverage'][0]['scorable_rows'] == 1


def test_financial_scorer_cannot_see_future_revision(monkeypatch):
    import pandas as pd
    from backtest import bt_runner as runner
    dates = pd.bdate_range('2020-01-01', '2021-06-30').strftime('%Y-%m-%d')
    codes = ['600000.SH', '600001.SH', '600002.SH']
    close = pd.DataFrame(100.0, index=dates, columns=codes)
    rows = []
    for number, code in enumerate(codes):
        rows.extend([(code[:6], '2019-03-31', '2019-04-30', 100.),
                     (code[:6], '2020-03-31', '2020-04-30', 100.+number*10)])
    fin = pd.DataFrame(rows, columns=['code6', 'end', 'ann', 'total_revenue'])
    fin['end'] = pd.to_datetime(fin['end']); fin['ann'] = pd.to_datetime(fin['ann'])
    monkeypatch.setattr(runner, '_load_fin', lambda: fin)
    monkeypatch.setattr(runner, '_compute_beta', lambda x: close)
    monkeypatch.setattr(runner, '_load_mv', lambda: pd.DataFrame([[100.,100.,100.]], index=['2019-12'], columns=codes))
    original = runner._script1_score(close)
    revision = pd.DataFrame([{'code6': '600000', 'end': pd.Timestamp('2020-03-31'),
                              'ann': pd.Timestamp('2025-04-30'), 'total_revenue': 999999.}])
    fin = pd.concat([fin, revision], ignore_index=True)
    pd.testing.assert_frame_equal(original, runner._script1_score(close))


def test_native_financials_use_same_revision_conflict_check(tmp_path):
    with sqlite3.connect(tmp_path / 'finance_ts.db') as connection:
        connection.execute('CREATE TABLE financials_ts(code TEXT,end_date TEXT,ann_date TEXT,total_revenue REAL,n_income REAL)')
        connection.executemany('INSERT INTO financials_ts VALUES(?,?,?,?,?)', [
            ('600000.SH', '2020-12-31', '2021-03-10', 100., 10.),
            ('600000.SH', '2020-12-31', '2021-03-10', 999., 10.)])
    with pytest.raises(ValueError, match='冲突版本'):
        read_financials(tmp_path)


def test_native_nonempty_quarter_is_not_complete_batch_evidence(tmp_path):
    with sqlite3.connect(tmp_path / 'finance_ts.db') as connection:
        connection.execute('CREATE TABLE financials_ts(code TEXT,end_date TEXT,ann_date TEXT,total_revenue REAL,n_income REAL)')
        periods = required_periods('2021-01-01', '2021-04-01')
        connection.executemany('INSERT INTO financials_ts VALUES(?,?,?,?,?)',
            [('600000.SH', p, str(int(p[:4])+1)+'-04-30', 100., 10.) for p in periods])
    rows, audit = read_financials(tmp_path)
    assert rows and audit['periods_verified'] is False
    with pytest.raises(ValueError, match='完整批次证据缺失'):
        read_financials(tmp_path, '2021-01-01', '2021-04-01')


def test_native_complete_batches_do_not_prove_original_vintages(tmp_path):
    import hashlib
    import json
    from data.fetch_financial_pit import _schema
    record = ('600000.SH', '2020-12-31', '2021-03-10', 100., 10.)
    members = json.dumps([record], separators=(',', ':'))
    with sqlite3.connect(tmp_path / 'finance_ts.db') as connection:
        _schema(connection)
        connection.execute('CREATE TABLE financials_ts(code TEXT,end_date TEXT,ann_date TEXT,total_revenue REAL,n_income REAL)')
        connection.execute('INSERT INTO financials_ts VALUES(?,?,?,?,?)', record)
        connection.execute('CREATE TABLE financials_ts_downloads AS SELECT * FROM financials_pit_downloads WHERE 0')
        connection.execute('INSERT INTO financials_ts_downloads(source,period,status,row_count,received_count,rejected_json,members_json,members_sha256) VALUES(?,?,?,?,?,?,?,?)',
            ('financials_ts', record[1], 'complete', 1, 1, '{}', members, hashlib.sha256(members.encode()).hexdigest()))
    rows, audit = read_financials(tmp_path)
    assert rows and audit['periods_verified'] is True
    assert any('原始历史版本' in reason for reason in audit['limitations'])


def test_corrupt_complete_batch_count_cannot_pass(tmp_path):
    db = tmp_path / 'finance_ts.db'
    store_period(db, '2020-12-31', [normalize(sample(), '2020-12-31')])
    with sqlite3.connect(db) as connection:
        connection.execute('UPDATE financials_pit_downloads SET received_count=999')
    with pytest.raises(ValueError, match='完整批次证据损坏'):
        read_financials(tmp_path)


def test_old_revisions_cannot_replace_missing_batch_member(tmp_path):
    db = tmp_path / 'finance_ts.db'
    store_period(db, '2020-12-31', [normalize(sample(), '2020-12-31'),
        normalize(sample(SECUCODE='600001.SH'), '2020-12-31')])
    with sqlite3.connect(db) as connection:
        connection.execute("DELETE FROM financials_pit_free WHERE code='600001.SH'")
        connection.execute("INSERT INTO financials_pit_free SELECT code,end_date,'2021-03-01',total_revenue,n_income,source,report_type,revision_policy,payload_sha256,downloaded_at FROM financials_pit_free")
    with pytest.raises(ValueError, match='完整批次证据损坏'):
        read_financials(tmp_path)


def test_script_score_uses_exact_validated_financial_input(monkeypatch):
    import pandas as pd
    from backtest import bt_runner as runner
    dates = pd.bdate_range('2020-01-01', '2021-06-30').strftime('%Y-%m-%d')
    close = pd.DataFrame(100., index=dates, columns=['600000.SH'])
    fin = pd.DataFrame([{'code6': '600000', 'end': pd.Timestamp('2019-03-31'),
                         'ann': pd.Timestamp('2019-04-30'), 'total_revenue': 100.},
                        {'code6': '600000', 'end': pd.Timestamp('2020-03-31'),
                         'ann': pd.Timestamp('2020-04-30'), 'total_revenue': 120.}])
    def forbidden_reload(*args, **kwargs):
        raise AssertionError('scoring must not switch sources or discard validated window')
    monkeypatch.setattr(runner, '_load_fin', forbidden_reload)
    monkeypatch.setattr(runner, '_compute_beta', lambda x: close)
    monkeypatch.setattr(runner, '_load_mv', lambda: pd.DataFrame([[100.]], index=['2019-12'], columns=close.columns))
    score = runner._script1_score(close, financials=fin)
    assert score.notna().any().any()
    assert score.attrs['financial_coverage']
