# free signals: https://194-242-56-10.sslip.io/m/gh
"""Calendar caching must preserve validation and immediate file invalidation."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest

from data import pipeline_runtime as runtime


NOW = datetime(2026, 11, 4, 18)


def write(path, final_open=1):
    path.write_text(json.dumps({'sessions': [
        {'date': '2026-11-02', 'is_open': 1},
        {'date': '2026-11-03', 'is_open': 1},
        {'date': '2026-11-04', 'is_open': final_open},
    ]}), encoding='utf-8')


def test_concurrent_warm_calendar_does_not_reparse_unchanged_file(tmp_path, monkeypatch):
    path = tmp_path / 'calendar.json'
    write(path)
    calls = []
    class CountDatetime(datetime):
        @classmethod
        def strptime(cls, value, pattern):
            calls.append(value)
            return datetime.strptime(value, pattern)
    monkeypatch.setattr(runtime, 'datetime', CountDatetime)
    config = {'trade_calendar_file': str(path)}
    with ThreadPoolExecutor(max_workers=8) as pool:
        result = list(pool.map(lambda _: runtime._expected_date(NOW, config), range(16)))
    assert result == [('2026-11-04', 'local_calendar')] * 16
    assert len(calls) == 3


@pytest.mark.parametrize('replace', [False, True])
def test_same_size_edit_preserving_mtime_is_immediately_visible(tmp_path, replace):
    path = tmp_path / 'calendar.json'
    write(path)
    config = {'trade_calendar_file': str(path)}
    assert runtime._expected_date(NOW, config) == ('2026-11-04', 'local_calendar')
    previous = path.stat()
    target = tmp_path / 'replacement.json' if replace else path
    write(target, final_open=0)
    assert target.stat().st_size == previous.st_size
    os.utime(target, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    if replace:
        target.replace(path)
    assert path.stat().st_mtime_ns == previous.st_mtime_ns
    assert runtime._expected_date(NOW, config) == ('2026-11-03', 'local_calendar')


@pytest.mark.parametrize('mutation', ['invalid_json', 'invalid_date', 'removed'])
def test_bad_calendar_never_reuses_former_valid_cache(tmp_path, mutation):
    path = tmp_path / 'calendar.json'
    write(path, final_open=0)
    config = {'trade_calendar_file': str(path)}
    assert runtime._expected_date(NOW, config) == ('2026-11-03', 'local_calendar')
    if mutation == 'removed':
        path.unlink()
    else:
        path.write_text('{' if mutation == 'invalid_json' else '["bad-date"]')
    assert runtime._expected_date(NOW, config) == ('2026-11-04', 'weekday_fallback')
    write(path)
    assert runtime._expected_date(NOW, config) == ('2026-11-04', 'local_calendar')


def test_closed_dates_define_coverage_bounds_and_preclose_cutoff(tmp_path):
    path = tmp_path / 'calendar.json'
    path.write_text(json.dumps({'dates': [
        {'cal_date': '20261102', 'is_open': 'true'},
        {'cal_date': '20261103', 'is_open': 0},
        {'cal_date': '20261104', 'is_open': 0},
    ]}))
    config = {'trade_calendar_file': str(path)}
    assert runtime._expected_date(NOW, config) == ('2026-11-02', 'local_calendar')
    assert runtime._expected_date(datetime(2026, 11, 4, 10), config) == ('2026-11-02', 'local_calendar')
    assert runtime._expected_date(datetime(2026, 11, 5, 18), config) == ('2026-11-05', 'weekday_fallback')
