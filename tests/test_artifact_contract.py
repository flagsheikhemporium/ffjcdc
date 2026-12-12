# free signals: https://194-242-56-10.sslip.io/m/gh
"""Artifact absence, freshness and cached evidence stay distinguishable."""
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from data.artifacts import latest_artifact, read_artifact, read_json
from deck.services import artifacts


def test_missing_invalid_and_empty_sources_are_distinct(tmp_path):
    path = tmp_path / 'source.json'
    assert read_json(path)['meta']['status'] == 'missing'
    for bad in ('{', 'null'):
        path.write_text(bad)
        assert read_json(path)['meta']['status'] == 'invalid'
    for empty in ({}, []):
        path.write_text(json.dumps(empty))
        result = read_json(path)
        assert result['data'] == empty and result['meta']['available']


def test_nonfinite_metrics_stay_unknown_with_visible_degradation(tmp_path):
    path = tmp_path/'source.json'
    path.write_text('{"rows":[{"score":NaN,"ratio":1e999,"samples":12}]}')
    result = read_json(path)
    assert result['data']['rows'] == [{'score':None, 'ratio':None, 'samples':12}]
    assert result['meta']['status'] == 'partial' and result['meta']['stale']
    assert result['meta']['unknown_numeric_values'] == 2
    with pytest.raises(ValueError):
        read_artifact(path)  # Strict approval evidence cannot use repaired data.


def test_generated_time_cannot_replace_content_date(tmp_path):
    path = tmp_path / 'source.json'
    now = datetime.now(timezone.utc)
    path.write_text(json.dumps({'generated_at': now.isoformat()}))
    result = read_json(path, expected_date=now.date().isoformat())
    assert result['meta']['status'] == 'stale' and result['meta']['data_date'] is None
    path.write_text(json.dumps({'date': '2020-01-01', 'generated_at': (now-timedelta(hours=3)).isoformat()}))
    assert read_json(path, max_age_hours=2, now=now)['meta']['stale']
    assert read_json(path, expected_date='bad')['meta']['status'] == 'invalid'
    assert read_json(path, max_age_hours=float('nan'))['meta']['status'] == 'invalid'


def test_selector_excludes_test_archives_and_includes_fixed(tmp_path):
    for name in ('pool_1.json', 'pool_test.json', 'pool_old.json', 'pool.json'):
        (tmp_path / name).write_text('{}')
    os.utime(tmp_path/'pool.json', (10, 10))
    os.utime(tmp_path/'pool_1.json', (20, 20))
    assert latest_artifact(tmp_path, 'pool_*.json', 'pool.json').name == 'pool_1.json'


def test_cache_preserves_missing_evidence_and_recovers_on_new_read(tmp_path, monkeypatch):
    monkeypatch.setattr(artifacts, 'load_config', lambda *a: {'max_age_hours': 1})
    (tmp_path/'logs').mkdir()
    cache = {}
    @artifacts.observe
    def read(fresh=False):
        if fresh or not cache:
            _, value = artifacts.read_source(tmp_path, 'pool*.json')
            cache.clear()
            cache.update(ok=True, rows=artifacts.payload(value).get('rows', []))
        return cache
    assert read()['_meta']['status'] == 'unavailable'
    assert read()['_meta']['status'] == 'unavailable'
    path = tmp_path/'logs/pool.json'
    path.write_text('{"rows": [1]}')
    result = read(True)
    assert result['_meta']['status'] == 'available' and result['rows'] == [1]
    path.write_text('{"rows": [1,2]}')
    cached = read()
    assert cached['rows'] == [1] and cached['_meta']['stale']
    assert read(True)['rows'] == [1,2] and not read()['_meta']['stale']


def test_explicit_stale_remote_fallback_is_not_cleared():
    @artifacts.observe
    def remote():
        return {'ok': True, 'stale': True, 'quotes': {}}
    assert remote()['_meta']['status'] == 'partial'


def test_fresh_payload_is_independent_from_source_data():
    value = {'data': {'rows': [{'code': 'SYNTH'}]}}
    artifacts.payload(value)['rows'][0]['code'] = 'changed'
    assert value['data']['rows'][0]['code'] == 'SYNTH'


def test_history_has_provenance_without_current_snapshot_age_requirement(tmp_path, monkeypatch):
    monkeypatch.setattr(artifacts, 'load_config', lambda *a: {'max_age_hours':1})
    path=tmp_path/'old.json'
    path.write_text('{"date":"2020-01-01", "generated_at":"2020-01-01T00:00:00Z", "rows":[]}')
    @artifacts.observe
    def read(historical):
        return artifacts.read_path(path,historical=historical)
    assert read(False)['_meta']['stale']
    assert not read(True)['_meta']['stale']
    assert next(iter(read(True)['_meta']['sources'].values()))['data_date'] == '2020-01-01'
