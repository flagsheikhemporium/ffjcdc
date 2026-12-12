# free signals: https://194-242-56-10.sslip.io/m/gh
"""Metadata writers/migrations/rebuilds run only against temporary synthetic DBs."""
import json
import sqlite3

import pandas as pd
import pytest

from data.cache import DailyCache
from scripts.rebuild_bar_meta import audit_database, rebuild_metadata


def prices(dates, codes=None):
    result = pd.DataFrame({"date": dates, "open": 10.0, "high": 11.0, "low": 9.0,
                           "close": 10.5, "preclose": 10.0, "volume": 100, "amount": 1000,
                           "turn": None, "pct_chg": None, "is_st": None})
    if codes:
        result["code"] = codes
    return result


def test_batch_meta_accumulates_and_overlap_does_not_inflate_count(tmp_path):
    cache = DailyCache(tmp_path / "bars.db")
    cache.put_daily_batch(prices(["2026-01-01", "2026-01-02"], ["A.SH", "A.SH"]))
    cache.put_daily_batch(prices(["2026-01-02", "2026-01-05", "2026-01-05"], ["A.SH", "A.SH", "B.SH"]))
    meta = cache.get_meta("A.SH")
    assert (meta["start_date"], meta["end_date"], meta["rows"]) == ("2026-01-01", "2026-01-05", 3)
    assert meta["metadata_status"] == "current"
    assert cache.get_meta("B.SH")["rows"] == 1
    assert audit_database(cache.db_path)["drift_groups"] == 0


def test_readonly_meta_recovers_legacy_drift_without_mutating_it(tmp_path):
    cache = DailyCache(tmp_path / "bars.db")
    cache.put_daily("A.SH", prices(["2026-01-01", "2026-01-02"]))
    with sqlite3.connect(cache.db_path) as connection:
        connection.execute("UPDATE bar_meta SET end_date='2099-01-01',rows=999")
    readonly = DailyCache(cache.db_path, read_only=True)
    meta = readonly.get_meta("A.SH")
    assert meta["end_date"] == "2026-01-02" and meta["rows"] == 2
    assert meta["metadata_status"] == "recovered_from_bars"
    assert not readonly.covers("A.SH", "2026-01-01", "2090-01-01")
    with sqlite3.connect(cache.db_path) as connection:
        assert connection.execute("SELECT rows FROM bar_meta").fetchone()[0] == 999


def test_readonly_legacy_database_without_meta_is_not_migrated_on_read(tmp_path):
    cache = DailyCache(tmp_path / "bars.db")
    cache.put_daily("A.SH", prices(["2026-01-01"]))
    with sqlite3.connect(cache.db_path) as connection:
        connection.execute("DROP TABLE bar_meta")
    readonly = DailyCache(cache.db_path, read_only=True)
    assert readonly.get_meta("A.SH")["rows"] == 1
    with sqlite3.connect(cache.db_path) as connection:
        assert not connection.execute("SELECT name FROM sqlite_master WHERE name='bar_meta'").fetchall()


@pytest.mark.parametrize("batch", [False, True])
def test_meta_failure_rolls_back_the_same_price_write_transaction(tmp_path, batch):
    cache = DailyCache(tmp_path / "bars.db")
    cache.put_daily("A.SH", prices(["2026-01-01"]))
    with sqlite3.connect(cache.db_path) as connection:
        connection.execute("CREATE TRIGGER meta_fail BEFORE UPDATE ON bar_meta BEGIN SELECT RAISE(ABORT,'synthetic'); END")
    with pytest.raises(sqlite3.IntegrityError):
        if batch:
            cache.put_daily_batch(prices(["2026-01-02"], ["A.SH"]))
        else:
            cache.put_daily("A.SH", prices(["2026-01-02"]))
    assert cache.get_daily("A.SH").date.tolist() == ["2026-01-01"]
    assert cache.get_meta("A.SH")["rows"] == 1


def test_calendar_coverage_detects_internal_missing_session(tmp_path, monkeypatch):
    import data.cache as module
    calendar = tmp_path / "calendar.json"
    calendar.write_text(json.dumps({"sessions": ["2026-01-01", "2026-01-02", "2026-01-05"]}))
    monkeypatch.setattr(module, "load_params", lambda: {"data": {"trade_calendar_file": str(calendar)}})
    cache = DailyCache(tmp_path / "bars.db")
    cache.put_daily("A.SH", prices(["2026-01-01", "2026-01-05"]))
    assert not cache.covers("A.SH", "2026-01-01", "2026-01-05")
    cache.put_daily("A.SH", prices(["2026-01-02"]))
    assert cache.covers("A.SH", "2026-01-01", "2026-01-05")


def test_rebuild_is_reversible_and_never_changes_prices(tmp_path):
    cache = DailyCache(tmp_path / "bars.db")
    cache.put_daily("A.SH", prices(["2026-01-01", "2026-01-02"]))
    with sqlite3.connect(cache.db_path) as connection:
        original_prices = connection.execute("SELECT * FROM daily_bar ORDER BY code,date,adjust").fetchall()
        connection.execute("UPDATE bar_meta SET rows=99,end_date='2099-01-01'")
        original_meta = connection.execute("SELECT * FROM bar_meta ORDER BY code,adjust").fetchall()
    result = rebuild_metadata(cache.db_path, tmp_path / "backups")
    assert result["before"]["drift_groups"] == 1 and result["after"]["drift_groups"] == 0
    assert result["quote_signature_before"] == result["quote_signature_after"]
    rollback = rebuild_metadata(cache.db_path, tmp_path / "backups", restore_from=result["backup_path"])
    assert rollback["status"] == "restored"
    with sqlite3.connect(cache.db_path) as connection:
        assert connection.execute("SELECT * FROM bar_meta ORDER BY code,adjust").fetchall() == original_meta
        assert connection.execute("SELECT * FROM daily_bar ORDER BY code,date,adjust").fetchall() == original_prices


def test_rebuild_authorizer_blocks_quote_mutation_by_unexpected_trigger(tmp_path):
    cache = DailyCache(tmp_path / "bars.db")
    cache.put_daily("A.SH", prices(["2026-01-01"]))
    with sqlite3.connect(cache.db_path) as connection:
        connection.execute("CREATE TRIGGER unsafe_meta AFTER INSERT ON bar_meta BEGIN UPDATE daily_bar SET close=999; END")
        original_meta = connection.execute("SELECT * FROM bar_meta").fetchall()
    with pytest.raises(sqlite3.DatabaseError):
        rebuild_metadata(cache.db_path, tmp_path / "backups")
    with sqlite3.connect(cache.db_path) as connection:
        assert connection.execute("SELECT close FROM daily_bar").fetchone()[0] == 10.5
        assert connection.execute("SELECT * FROM bar_meta").fetchall() == original_meta


def test_readonly_waits_for_writer_with_configured_timeout(tmp_path, monkeypatch):
    import threading
    import time
    import data.cache as module
    path = tmp_path / 'bars.db'
    cache = DailyCache(path)
    cache.put_daily('A.SH', prices(['2026-01-01']))
    monkeypatch.setattr(module, 'load_params', lambda: {'data': {'sqlite_read_timeout_s': 1}})
    ready = threading.Event()
    def writer():
        connection = sqlite3.connect(path)
        try:
            connection.execute('BEGIN EXCLUSIVE')
            ready.set()
            time.sleep(0.1)
            connection.rollback()
        finally:
            connection.close()
    thread = threading.Thread(target=writer)
    thread.start()
    assert ready.wait(timeout=1)
    try:
        assert DailyCache(path, read_only=True).get_daily('A.SH').shape[0] == 1
    finally:
        thread.join(timeout=2)


@pytest.mark.parametrize("batch", [False, True])
def test_downloaded_rows_wait_for_a_temporary_writer_lock(tmp_path, monkeypatch, batch):
    import threading
    import time
    import data.cache as module
    cache = DailyCache(tmp_path / 'bars.db')
    monkeypatch.setattr(module, 'load_params', lambda: {'data': {'sqlite_write_timeout_s': 1}})
    ready = threading.Event()

    def competing_writer():
        with sqlite3.connect(cache.db_path) as connection:
            connection.execute('BEGIN IMMEDIATE')
            ready.set()
            time.sleep(0.1)

    thread = threading.Thread(target=competing_writer)
    thread.start()
    assert ready.wait(timeout=1)
    try:
        if batch:
            assert cache.put_daily_batch(prices(['2026-01-01'], ['A.SH'])) == 1
        else:
            assert cache.put_daily('A.SH', prices(['2026-01-01'])) == 1
        assert cache.get_meta('A.SH')['rows'] == 1
    finally:
        thread.join(timeout=2)
