"""Pipeline primitives use temporary databases and local process locks only."""
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from data import pipeline_runtime as runtime


@pytest.fixture
def small_coverage(monkeypatch):
    monkeypatch.setattr(runtime, "load_params", lambda: {"data": {"minimum_daily_coverage": 2}})


def bars(tmp_path, rows):
    path = tmp_path / "bars.db"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE daily_bar(code TEXT,date TEXT,adjust TEXT)")
        connection.executemany("INSERT INTO daily_bar VALUES(?,?,?)", rows)
    return path


def test_freshness_rejects_old_data_even_when_database_was_just_written(tmp_path, small_coverage):
    path = bars(tmp_path, [("A.SH", "2026-03-10", "qfq"), ("B.SH", "2026-03-10", "qfq")])
    result = runtime.data_freshness(path, now=datetime(2026, 11, 2, 18))
    assert not result["ok"]
    assert result["data_date"] == "2026-03-10"
    assert result["expected_date"] == "2026-11-02"


def test_freshness_requires_current_day_coverage(tmp_path, small_coverage):
    path = bars(tmp_path, [("A.SH", "2026-11-02", "qfq"), ("B.SH", "2026-10-30", "qfq")])
    assert not runtime.data_freshness(path, now=datetime(2026, 11, 2, 18))["ok"]
    with sqlite3.connect(path) as connection:
        connection.execute("INSERT INTO daily_bar VALUES('B.SH','2026-11-02','qfq')")
    assert runtime.data_freshness(path, now=datetime(2026, 11, 2, 18))["ok"]


def test_cached_freshness_is_isolated_and_does_not_hide_new_rows(tmp_path, small_coverage, monkeypatch):
    path = bars(tmp_path, [("A.SH", "2026-11-02", "qfq"), ("B.SH", "2026-11-02", "qfq")])
    assert runtime.data_freshness(path, now=datetime(2026, 11, 2, 18))["ok"]
    original = runtime.sqlite3.connect
    calls = []
    def connect(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)
    monkeypatch.setattr(runtime.sqlite3, "connect", connect)
    second = runtime.data_freshness(path, now=datetime(2026, 11, 2, 18))
    assert second["ok"] and calls == []
    second["ok"] = False
    assert runtime.data_freshness(path, now=datetime(2026, 11, 2, 18))["ok"]
    with original(path) as connection:
        connection.execute("INSERT INTO daily_bar VALUES('A.SH','2099-01-01','qfq')")
    assert not runtime.data_freshness(path, now=datetime(2026, 11, 2, 18))["ok"]
    assert calls == [1]


def test_missing_database_is_not_created(tmp_path, small_coverage):
    path = tmp_path / "missing" / "bars.db"
    assert not runtime.data_freshness(path)["ok"]
    assert not path.parent.exists()


def test_local_calendar_handles_closed_weekday(tmp_path, monkeypatch):
    import json
    calendar = tmp_path / "calendar.json"
    calendar.write_text(json.dumps({"sessions": [
        {"date": "2026-10-30", "is_open": 1}, {"date": "2026-11-02", "is_open": 0},
    ]}))
    monkeypatch.setattr(runtime, "load_params", lambda: {"data": {
        "minimum_daily_coverage": 2, "trade_calendar_file": str(calendar),
    }})
    path = bars(tmp_path, [("A.SH", "2026-10-30", "qfq"), ("B.SH", "2026-10-30", "qfq")])
    result = runtime.data_freshness(path, now=datetime(2026, 11, 2, 18))
    assert result["ok"]
    assert result["calendar_source"] == "local_calendar"
    assert result["expected_date"] == "2026-10-30"


def test_process_lock_is_exclusive_and_releases_after_exception(tmp_path):
    path = tmp_path / "pipeline.lock"
    with pytest.raises(ValueError):
        with runtime.process_lock(path):
            with pytest.raises(runtime.PipelineBusy):
                with runtime.process_lock(path):
                    pytest.fail("second owner entered")
            assert path.exists()
            raise ValueError("synthetic failure")
    assert not path.exists()
    with runtime.process_lock(path):
        assert path.exists()
    assert not path.exists()


def test_steps_expose_skips_and_stale_data_cannot_be_success():
    steps = [runtime.step_result("source", "skipped", "unconfigured")]
    result = runtime.pipeline_summary(steps, {"ok": False, "data_date": "2026-03-10"})
    assert result["status"] == "done_with_issues"
    assert result["skipped_steps"] == ["source"]
    assert not runtime.normalize_result("missing return", None)


def test_failed_and_skipped_step_evidence_survives_nested_json_serialization(tmp_path):
    import json
    steps = [runtime.step_result('source', 'failed', 'connection error', returncode=1),
             runtime.step_result('minutes', 'skipped', 'not configured')]
    report = runtime.pipeline_summary(steps, {'ok': False, 'data_date': '2026-11-02'})
    path = tmp_path / 'status.json'
    runtime.atomic_json(path, {'result': report, 'tuple': tuple(steps)})
    loaded = json.loads(path.read_text())
    assert loaded['result']['steps'] == [dict(step) for step in steps]
    assert loaded['tuple'][0]['returncode'] == 1
    assert loaded['result']['steps'][1]['reason'] == 'not configured'


def test_future_dates_fail_even_with_complete_expected_day(tmp_path, small_coverage):
    path = bars(tmp_path, [("A.SH", "2026-11-02", "qfq"), ("B.SH", "2026-11-02", "qfq"),
                           ("A.SH", "2099-01-01", "qfq")])
    result = runtime.data_freshness(path, now=datetime(2026, 11, 2, 18))
    assert not result["ok"]
    assert result["latest_date"] == "2099-01-01"
    assert "未来" in result["reason"]


def test_preclose_partial_today_does_not_replace_verified_previous_day(tmp_path, small_coverage):
    path = bars(tmp_path, [("A.SH", "2026-10-30", "qfq"), ("B.SH", "2026-10-30", "qfq"),
                           ("A.SH", "2026-11-02", "qfq")])
    result = runtime.data_freshness(path, now=datetime(2026, 11, 2, 10))
    assert result["ok"]
    assert result["data_date"] == result["expected_date"] == "2026-10-30"
    assert result["latest_date"] == "2026-11-02"
    assert result["partial_current_day"]


def test_process_lock_is_reclaimed_after_owner_process_crashes(tmp_path):
    import os
    import subprocess
    import sys
    path = tmp_path / "crash.lock"
    script = "from pathlib import Path; import os,sys; from data.pipeline_runtime import process_lock; " \
             "lock=process_lock(Path(sys.argv[1])); lock.__enter__(); os._exit(23)"
    result = subprocess.run([sys.executable, "-c", script, str(path)],
                            cwd=Path(runtime.__file__).resolve().parent.parent,
                            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, capture_output=True, timeout=10)
    assert result.returncode == 23
    assert path.exists()
    with runtime.process_lock(path):
        assert path.exists()
    assert not path.exists()
