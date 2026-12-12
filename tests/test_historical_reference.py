"""Independent evidence fixtures; no network and no quote cache writer."""
import csv
import hashlib
import json

import pytest

from data.config import load_config
from data.historical_reference import audit_calendar, build, validate_census


@pytest.fixture(autouse=True)
def calendar_decoder(monkeypatch):
    monkeypatch.setattr('data.historical_reference.parse_calendar',
                        lambda *_: ['2025-01-02', '2025-01-03'])


def put(root, name, data):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding='utf-8')
    return path


def raw(root, identity):
    path = root / 'reference' / 'raw' / (identity + '.bin')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(('synthetic independent ' + identity).encode())
    return {'source': identity, 'raw_file': str(path),
            'raw_sha256': hashlib.sha256(path.read_bytes()).hexdigest()}


def fixture(root):
    cfg = load_config('historical_reference')
    cfg['coverage'] = {'start': '2025-01-02', 'end': '2025-01-03'}
    for index, entry in enumerate(cfg['active_directories']):
        market = entry['market']
        put(root, entry['file'], {'status': 'success', 'market': market,
            'as_of': '2025-01-03', 'source': [raw(root, 'active_' + market)], 'count': 1,
            'stocks': [{'std_code': f'{index:06d}.{market}', 'listed_date': '2020-01-02',
                        'source': 'active_' + market}]})
    source = raw(root, 'terminated_SH')
    put(root, cfg['termination_manifest'], {'status': 'success', 'independent_of_prices': True,
        'rows': 1, 'sources': [{**source, 'market': 'SH', 'status': 'success'}]})
    path = root / cfg['termination_file']
    with path.open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=['std_code', 'market', 'security_type',
                                                    '上市日期', '终止上市日期', 'source'])
        writer.writeheader()
        writer.writerow({'std_code': '600001.SH', 'market': 'SH', 'security_type': 'A',
                         '上市日期': '2000-01-01', '终止上市日期': '2021-01-01',
                         'source': source['source']})
    put(root, cfg['calendar_file'], {**raw(root, 'sina_trade_dates'), 'status': 'success',
        'independent_of_prices': True, 'markets': ['SH', 'SZ'],
        'start_date': '2025-01-02', 'end_date': '2025-01-03',
        'sessions': ['2025-01-02', '2025-01-03']})
    return cfg


def certified(root):
    source = raw(root, 'full_history')
    return {'status': 'verified', 'independent_of_prices': True,
            'evidence_type': 'complete_listing_event_history',
            'complete_listing_history': True, 'complete_code_history': True,
            'coverage_start': '2019-01-01', 'coverage_end': '2025-12-31',
            'markets': ['SH', 'SZ', 'BJ'], 'sources': [source],
            'securities': [{'code': '600001.SH', 'listed_date': '2000-01-01',
                             'delisted_date': '2021-01-01', 'source': source['source']}]}


def test_current_and_termination_directories_never_become_verified_census(tmp_path):
    cfg = fixture(tmp_path)
    result = build(cfg, tmp_path)
    candidate = json.loads((tmp_path / cfg['candidate_file']).read_text())
    assert result['candidate_count'] == 4 and candidate['status'] == 'unverified'
    assert candidate['coverage_start'] is None and candidate['coverage_end'] is None
    assert any('BJ缺少终止' in reason for reason in result['gaps'])
    assert result['calendar']['status'] == 'incomplete'
    assert result['calendar']['missing_markets'] == ['BJ']
    assert not (tmp_path / cfg['verified_census_file']).exists()
    assert not (tmp_path / 'bars.db').exists()


def test_missing_inputs_do_not_crash_or_create_census(tmp_path):
    result = build(load_config('historical_reference'), tmp_path)
    assert result['status'] == 'unverified' and result['candidate_count'] == 0
    assert result['historical_universe']['status'] == 'unverified'


def test_hash_tampering_excludes_directory(tmp_path):
    cfg = fixture(tmp_path)
    path = tmp_path / cfg['active_directories'][0]['file']
    data = json.loads(path.read_text())
    (tmp_path / 'reference/raw/active_SH.bin').write_bytes(b'tampered')
    result = build(cfg, tmp_path)
    assert result['candidate_count'] == 3
    assert any('SHA256不匹配' in reason for reason in result['gaps'])


def test_missing_listing_date_is_not_inferred_from_market_inception(tmp_path):
    cfg = fixture(tmp_path)
    path = tmp_path / cfg['active_directories'][2]['file']
    data = json.loads(path.read_text())
    data['stocks'][0]['listed_date'] = None
    path.write_text(json.dumps(data))
    result = build(cfg, tmp_path)
    assert result['candidate_count'] == 3 and 'BJ' not in result['market_counts']


def test_duplicate_code_events_are_reported_without_flattening(tmp_path):
    cfg = fixture(tmp_path)
    path = tmp_path / cfg['active_directories'][0]['file']
    data = json.loads(path.read_text())
    data['stocks'][0]['std_code'] = '600001.SH'
    path.write_text(json.dumps(data))
    result = build(cfg, tmp_path)
    assert result['candidate_count'] == 4
    assert any('区间冲突' in reason for reason in result['gaps'])


def test_calendar_rejects_syntactically_valid_but_unhashed_evidence(tmp_path):
    cfg = fixture(tmp_path)
    (tmp_path / 'reference/raw/sina_trade_dates.bin').write_bytes(b'tampered')
    result = audit_calendar(tmp_path, cfg, '2025-01-02', '2025-01-03', ['SH', 'SZ'])
    assert result['status'] == 'unverified' and 'SHA256不匹配' in result['reason']


@pytest.mark.parametrize('sessions', [
    ['2025-01-02', '2025-01-02', '2025-01-03'],
    ['2025-01-03', '2025-01-02'],
    ['2025-01-02', '2025-01-04']])
def test_calendar_rejects_duplicate_unsorted_or_weekend_dates(tmp_path, sessions):
    cfg = fixture(tmp_path)
    path = tmp_path / cfg['calendar_file']
    data = json.loads(path.read_text())
    data.update(sessions=sessions, end_date=sessions[-1])
    path.write_text(json.dumps(data))
    assert audit_calendar(tmp_path, cfg, '2025-01-02', '2025-01-03', ['SH'])['status'] == 'unverified'


def test_import_requires_explicit_event_and_identity_completeness(tmp_path):
    data = certified(tmp_path)
    data['complete_code_history'] = False
    with pytest.raises(ValueError, match='完整性'):
        validate_census(data, tmp_path, '2025-01-02', '2025-01-03', ['SH', 'SZ', 'BJ'])


def test_import_requires_each_security_to_bind_real_source(tmp_path):
    data = certified(tmp_path)
    data['securities'][0]['source'] = 'unknown'
    with pytest.raises(ValueError, match='未绑定'):
        validate_census(data, tmp_path, '2025-01-02', '2025-01-03', ['SH', 'SZ', 'BJ'])


def test_import_preserves_old_census_when_new_evidence_is_invalid(tmp_path):
    cfg = fixture(tmp_path)
    cfg['independent_census_file'] = 'reference/input_census.json'
    data = certified(tmp_path)
    data['securities'].append(dict(data['securities'][0]))
    put(tmp_path, cfg['independent_census_file'], data)
    prior = put(tmp_path, cfg['verified_census_file'], {'prior': 'verified evidence'})
    result = build(cfg, tmp_path)
    assert result['status'] == 'unverified'
    assert json.loads(prior.read_text()) == {'prior': 'verified evidence'}


def test_independent_certified_import_is_not_replaced_by_candidates(tmp_path):
    cfg = fixture(tmp_path)
    cfg['independent_census_file'] = 'reference/input_census.json'
    put(tmp_path, cfg['independent_census_file'], certified(tmp_path))
    result = build(cfg, tmp_path)
    saved = json.loads((tmp_path / cfg['verified_census_file']).read_text())
    assert result['historical_universe']['status'] == 'verified'
    assert len(saved['securities']) == 1 and result['candidate_count'] == 4


def test_output_cannot_escape_private_reference_cache(tmp_path):
    cfg = fixture(tmp_path)
    cfg['candidate_file'] = 'publish/census.json'
    with pytest.raises(ValueError, match='私有缓存'):
        build(cfg, tmp_path)


def test_candidate_cannot_overwrite_the_verified_census(tmp_path):
    cfg = fixture(tmp_path)
    prior = put(tmp_path, cfg['verified_census_file'], {'prior': 'verified evidence'})
    cfg['candidate_file'] = cfg['verified_census_file']
    with pytest.raises(ValueError, match='必须独立'):
        build(cfg, tmp_path)
    assert json.loads(prior.read_text()) == {'prior': 'verified evidence'}
