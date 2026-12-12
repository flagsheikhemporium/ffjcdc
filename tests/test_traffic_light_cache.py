# free signals: https://194-242-56-10.sslip.io/m/gh
"""Equal-weight caches bind exact DB/WAL versions and parquet bytes."""
import json
import sqlite3

import pandas as pd
import pytest

from data import traffic_light as traffic


@pytest.fixture
def source(tmp_path, monkeypatch):
    db = tmp_path/'bars.db'
    monkeypatch.setattr(traffic, 'BARS_DB', str(db))
    monkeypatch.setattr(traffic, 'EQ_PARQUET', tmp_path/'eq.parquet')
    con = sqlite3.connect(db)
    con.execute('PRAGMA journal_mode=WAL')
    con.execute('CREATE TABLE daily_bar(date TEXT, code TEXT, close REAL, adjust TEXT)')
    con.executemany('INSERT INTO daily_bar VALUES (?,?,?,?)', [
        ('2026-01-30','SYNTH',10,'qfq'), ('2026-02-27','SYNTH',11,'qfq')])
    con.commit()
    yield con
    con.close()


def test_reuses_valid_cache_and_rebuilds_on_wal_update(source, monkeypatch):
    first = traffic.load_eq()
    assert first.iloc[0] == pytest.approx(.1)
    assert first.attrs['provenance']['cache_status'] == 'rebuilt'
    assert traffic.load_eq().attrs['provenance']['cache_status'] == 'hit'
    # Keep the writer open: the committed update is still in WAL.
    source.execute("INSERT INTO daily_bar VALUES ('2026-03-31','SYNTH',22,'qfq')")
    source.commit()
    fresh = traffic.load_eq()
    assert fresh.loc['2026-03'] == 1 and fresh.attrs['provenance']['cache_status'] == 'rebuilt'
    assert fresh.attrs['provenance']['data_date'] == '2026-03-31'


def test_hash_mismatch_or_corrupt_cache_never_becomes_current(source):
    traffic.load_eq()
    pd.DataFrame({'eq': [999]}, index=['2026-02']).to_parquet(traffic.EQ_PARQUET)
    assert traffic.load_eq().iloc[0] == pytest.approx(.1)
    traffic.EQ_PARQUET.write_bytes(b'corrupt')
    assert traffic.load_eq().attrs['provenance']['cache_status'] == 'rebuilt'
    traffic.EQ_PARQUET.with_suffix('.meta.json').write_text('{')
    assert traffic.load_eq().attrs['provenance']['cache_status'] == 'rebuilt'


def test_source_change_during_computation_retries_stable_snapshot(source, monkeypatch):
    original = traffic._compute_eq
    attempts = []
    def compute(frame):
        attempts.append(len(frame))
        if len(attempts) == 1:
            source.execute("INSERT INTO daily_bar VALUES ('2026-03-31','SYNTH',22,'qfq')")
            source.commit()
        return original(frame)
    monkeypatch.setattr(traffic, '_compute_eq', compute)
    assert traffic.load_eq().loc['2026-03'] == 1
    assert attempts == [2,3]


def test_continuously_changing_source_fails_without_publishing(source, monkeypatch):
    original = traffic._compute_eq
    def compute(frame):
        result = original(frame)
        source.execute('UPDATE daily_bar SET close=close+1')
        source.commit()
        return result
    monkeypatch.setattr(traffic, '_compute_eq', compute)
    with pytest.raises(RuntimeError, match='持续变更'):
        traffic.load_eq()
    assert not traffic.EQ_PARQUET.exists()


def test_empty_market_is_explicitly_insufficient(source):
    source.execute('DELETE FROM daily_bar')
    source.commit()
    assert traffic.load_eq().empty
    meta = json.loads(traffic.EQ_PARQUET.with_suffix('.meta.json').read_text())
    assert meta['status'] == 'insufficient_data' and meta['data_date'] is None
    assert traffic.load_eq().empty
