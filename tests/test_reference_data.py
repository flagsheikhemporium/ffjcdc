# free signals: https://194-242-56-10.sslip.io/m/gh
"""Independent-reference fixtures never fetch data or open the real quote DB."""
import copy
import csv
import io
import json
from datetime import date

import pytest

from data.config import load_config
from data.reference_data import parse_delisted, refresh_calendar, refresh_delisted


def configuration():
    return copy.deepcopy(load_config('reference_data'))


def sse_payload(**updates):
    row = {'COMPANY_CODE': '600001', 'COMPANY_ABBR': '合成证券', 'LIST_DATE': '19980122',
           'DELIST_DATE': '20210913', 'STOCK_TYPE': '1'}
    row.update(updates)
    return json.dumps({'result': [row], 'pageHelp': {'total': 1}}, ensure_ascii=False).encode()


def test_official_market_and_raw_termination_dates_are_preserved():
    source = configuration()['delisted']['sources'][0]
    row = parse_delisted(sse_payload(COMPANY_CODE='900951', STOCK_TYPE='2'), source)[0]
    assert row['std_code'] == '900951.SH' and row['security_type'] == 'B'
    assert row['终止上市日期'] == '2021-09-13'
    assert row['source_raw_delist_date'] == '20210913'
    assert '暂停上市日期' not in row


def test_partial_pagination_and_missing_termination_date_are_rejected():
    source = configuration()['delisted']['sources'][0]
    truncated = json.loads(sse_payload())
    truncated['pageHelp']['total'] = 2
    with pytest.raises(ValueError, match='分页'):
        parse_delisted(json.dumps(truncated).encode(), source)
    with pytest.raises(ValueError, match='真实终止'):
        parse_delisted(sse_payload(DELIST_DATE='-'), source)


def test_szse_workbook_normalizes_code_without_losing_raw_date():
    import pandas as pd
    source = configuration()['delisted']['sources'][1]
    stream = io.BytesIO()
    pd.DataFrame([{'证券代码': 3, '证券简称': '合成样本', '上市日期': '1991-01-14',
                   '终止上市日期': '2025-06-14'}]).to_excel(stream, index=False)
    row = parse_delisted(stream.getvalue(), source)[0]
    assert row['code'] == '000003' and row['market'] == 'SZ'
    assert row['source_raw_delist_date'] == '2025-06-14'


def test_delisted_failure_preserves_previous_combined_list(tmp_path):
    config = configuration()
    prior = tmp_path / config['delisted']['output_file']
    prior.write_text('previous data')
    def download(source, settings):
        if source['market'] == 'SZ':
            raise TimeoutError('synthetic timeout')
        return sse_payload()
    result = refresh_delisted(config, tmp_path, download)
    assert result['status'] == 'failed'
    assert result['covered_markets'] == ['SH']
    assert result['missing_markets'] == ['BJ', 'SZ']
    assert prior.read_text() == 'previous data'
    assert not (tmp_path / 'bars.db').exists()


def test_successful_list_explicitly_exposes_missing_market(tmp_path):
    config = configuration()
    config['delisted']['sources'] = config['delisted']['sources'][:1]
    result = refresh_delisted(config, tmp_path, lambda *_: sse_payload())
    assert result['status'] == 'success' and not result['full_market_coverage']
    assert result['missing_markets'] == ['BJ', 'SZ']
    with open(result['output_file'], encoding='utf-8-sig') as handle:
        assert next(csv.DictReader(handle))['std_code'] == '600001.SH'


def test_short_calendar_preserves_existing_file_and_reports_real_bounds(tmp_path, monkeypatch):
    import data.reference_data as module
    config = configuration()
    path = tmp_path / config['calendar']['output_file']
    path.parent.mkdir(parents=True)
    path.write_text('previous calendar')
    monkeypatch.setattr(module, 'parse_calendar', lambda *_: ['2025-01-02', '2025-12-31'])
    result = refresh_calendar(config, tmp_path, lambda *_: b'fixture', today=date(2026, 11, 2))
    assert result['status'] == 'failed' and result['end_date'] == '2025-12-31'
    assert path.read_text() == 'previous calendar'


def test_calendar_writes_only_downloaded_sessions_atomically(tmp_path, monkeypatch):
    import data.reference_data as module
    config = configuration()
    sessions = ['2018-12-31', '2019-01-02', '2026-12-31']
    monkeypatch.setattr(module, 'parse_calendar', lambda *_: sessions)
    result = refresh_calendar(config, tmp_path, lambda *_: b'fixture', today=date(2026, 11, 2))
    saved = json.loads((tmp_path / config['calendar']['output_file']).read_text())
    assert result['status'] == 'success' and saved['sessions'] == sessions
    assert saved['coverage_basis'] == 'downloaded_source_sessions'
    assert not (tmp_path / 'bars.db').exists()


def test_backfill_uses_market_and_never_treats_suspension_as_termination(tmp_path):
    from data.backfill_delisted import load_targets, to_std
    assert to_std('920001') == '920001.BJ'
    assert to_std('900951', 'SH') == '900951.SH'
    path = tmp_path / 'delisted.csv'
    path.write_text('code,market,security_type,上市日期,终止上市日期,暂停上市日期\n'
                    '600001,SH,A,1998-01-01,2021-09-13,\n'
                    '920001,BJ,A,2024-01-01,2025-09-01,\n'
                    '600002,SH,A,2000-01-01,,2024-01-01\n', encoding='utf-8')
    assert load_targets(path=path) == [('600001.SH', '', '2019-01-01', '2021-09-13')]


def test_backfill_dry_run_does_not_construct_cache(tmp_path, monkeypatch):
    import data.backfill_delisted as module
    monkeypatch.setattr(module, 'load_targets', lambda **_: [])
    monkeypatch.setattr(module, 'log', lambda *_: None)
    monkeypatch.setattr(module, 'PROGRESS_FILE', tmp_path / 'missing.txt')
    monkeypatch.setattr(module, 'DailyCache', lambda: pytest.fail('dry-run constructed writer cache'))
    module.run(dry_run=True)


def test_backfill_aligns_basis_and_preserves_existing_quotes(tmp_path):
    import pandas as pd
    from data.cache import DailyCache
    from data.backfill_delisted import store_aligned
    cache = DailyCache(tmp_path / 'bars.db')
    original = pd.DataFrame({'date': ['2026-01-02', '2026-01-05', '2026-01-06'],
                             'open': 10., 'high': 11., 'low': 9., 'close': 10.})
    cache.put_daily('600001.SH', original, source='synthetic_old')
    incoming = pd.DataFrame({'date': ['2025-12-31', *original.date, '2026-01-07'],
                             'open': 20., 'high': 22., 'low': 18., 'close': 20.})
    assert store_aligned(cache, '600001.SH', incoming) == 2
    saved = cache.get_daily('600001.SH')
    assert saved.date.tolist() == ['2025-12-31', *original.date, '2026-01-07']
    assert saved.close.tolist() == [10.] * 5
    assert saved[saved.date.isin(original.date)].source.tolist() == ['synthetic_old'] * 3


def test_active_universe_requires_all_pages_and_keeps_market_codes(tmp_path):
    from data.reference_data import refresh_universe
    config = configuration()
    config['universe']['sources'] = [config['universe']['sources'][2]]
    config['universe']['expected_markets'] = ['BJ']
    seen = []
    def download(source, settings):
        page = int(source['form']['page'])
        seen.append(page)
        payload = [{'content': [{'xxzqdm': f'92000{page}', 'xxzqjc': '合成',
                                'fxssrq': '20250101', 'xxjsrq': '20261102'}],
                    'totalPages': 2, 'totalElements': 2}]
        return ('null(' + json.dumps(payload) + ');').encode()
    result = refresh_universe(config, tmp_path, download)
    assert seen == [0, 1] and result['status'] == 'success'
    saved = json.loads((tmp_path / config['universe']['output_file']).read_text())
    assert saved['codes'] == ['920000.BJ', '920001.BJ'] and saved['market_counts'] == {'BJ': 2}
    assert not (tmp_path / 'bars.db').exists()


def test_active_universe_missing_page_does_not_replace_old_combined_file(tmp_path):
    from data.reference_data import refresh_universe
    config = configuration()
    config['universe']['sources'] = [config['universe']['sources'][2]]
    config['universe']['expected_markets'] = ['BJ']
    path = tmp_path / config['universe']['output_file']
    path.parent.mkdir(parents=True)
    path.write_text('previous universe')
    def download(source, settings):
        if source['form']['page']:
            raise TimeoutError('synthetic timeout')
        return json.dumps([{'content': [], 'totalPages': 2, 'totalElements': 2}]).encode()
    result = refresh_universe(config, tmp_path, download)
    assert result['status'] == 'failed' and result['missing_markets'] == ['BJ']
    assert path.read_text() == 'previous universe'


def test_sse_single_page_cache_bounds_follow_requested_page(tmp_path):
    from data.reference_data import refresh_universe
    config = configuration()
    config['universe']['sources'] = [config['universe']['sources'][0]]
    config['universe']['expected_markets'] = ['SH']
    seen = []
    def download(source, settings):
        params = source['params']
        page = int(params['pageHelp.pageNo'])
        assert int(params['pageHelp.cacheSize']) == 1
        assert int(params['pageHelp.beginPage']) == page
        assert int(params['pageHelp.endPage']) == page
        seen.append(page)
        return json.dumps({'result': [{'A_STOCK_CODE': f'60000{page}', 'COMPANY_ABBR': '合成',
                                       'LIST_DATE': '20200101'}],
                           'pageHelp': {'pageCount': 3, 'total': 3}}).encode()
    result = refresh_universe(config, tmp_path, download)
    saved = json.loads((tmp_path / 'reference/active_universe_SH.json').read_text())
    assert seen == [1, 2, 3] and result['status'] == 'success'
    assert saved['codes'] == ['600001.SH', '600002.SH', '600003.SH']
    assert all(row['listed_date'] == '2020-01-01' for row in saved['stocks'])
    assert not (tmp_path / 'bars.db').exists()


def test_sse_repeated_cached_page_never_certifies_full_directory(tmp_path):
    from data.reference_data import refresh_universe
    config = configuration()
    config['universe']['sources'] = [config['universe']['sources'][0]]
    config['universe']['expected_markets'] = ['SH']
    old = tmp_path / 'reference/active_universe_SH.json'
    old.parent.mkdir(parents=True)
    old.write_text('previous verified list')
    repeated = json.dumps({'result': [{'A_STOCK_CODE': '600001', 'COMPANY_ABBR': '合成', 'LIST_DATE': '20200101'}],
                           'pageHelp': {'pageCount': 3, 'total': 3}}).encode()
    result = refresh_universe(config, tmp_path, lambda *_: repeated)
    assert result['status'] == 'failed' and result['missing_markets'] == ['SH']
    assert old.read_text() == 'previous verified list'
