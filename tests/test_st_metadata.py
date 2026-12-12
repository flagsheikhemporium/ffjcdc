import copy
import hashlib
import json
import sqlite3
import subprocess

import pytest

from data import st_metadata as st
from data.config import load_config


def setup(tmp_path, rows=None):
    database = tmp_path / "bars.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE daily_bar(code TEXT,date TEXT,open REAL,high REAL,low REAL,close REAL,"
                           "preclose REAL,volume REAL,amount REAL,turn REAL,pct_chg REAL,is_st INTEGER,"
                           "adjust TEXT,source TEXT,PRIMARY KEY(code,date,adjust))")
        for code, day, flag, adjust in rows or [
                ("600001.SH", "2025-04-28", None, "qfq"),
                ("600001.SH", "2025-04-29", 0, "qfq"),
                ("600001.SH", "2025-04-30", None, "qfq"),
                ("600001.SH", "2025-04-30", None, "hfq"),
                ("920001.BJ", "2025-04-30", None, "qfq")]:
            connection.execute("INSERT INTO daily_bar VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               (code, day, 10, 12, 9, 11, 10, 100, 1000, 1, 10, flag, adjust, "synthetic"))
    config = load_config("st_metadata")
    config.update(start_date="2025-04-01", end_date="2025-05-06", output_dir=str(tmp_path / "output"),
                  checkpoint_file=str(tmp_path / "checkpoint.json"), pipeline_lock=str(tmp_path / "pipeline.lock"),
                  minimum_interval_s=0)
    return database, config


def response(task, flags=None):
    flags = flags or {task["start_date"]: "0", task["end_date"]: "1"}
    rows = [[day, st._bs_code(task["code"]), flag, "1"] for day, flag in flags.items()]
    return ("login success!\n" + st._MARKER + json.dumps({"fields": st._FIELDS, "rows": rows}) + "\nlogout success!\n").encode()


def read(database):
    with sqlite3.connect(database) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute("SELECT * FROM daily_bar ORDER BY code,date,adjust")]


def test_collect_is_read_only_and_respects_exact_key_and_known_flags(tmp_path):
    database, config = setup(tmp_path)
    before = read(database)
    digest = hashlib.sha256(database.read_bytes()).hexdigest()
    result = st.collect(config, database, fetch=lambda task, *_: response(task))
    assert result["pending_rows"] == 2
    assert read(database) == before
    assert hashlib.sha256(database.read_bytes()).hexdigest() == digest
    plan = json.loads(open(result["plan_file"]).read())
    assert all(operation["original"]["adjust"] == "qfq" for operation in plan["operations"])
    assert all(operation["original"]["code"] == "600001.SH" for operation in plan["operations"])
    assert all(operation["original"]["is_st"] is None for operation in plan["operations"])
    assert plan["private_market_data_evidence"] and plan["do_not_publish"]


@pytest.mark.parametrize('error', [KeyboardInterrupt(), sqlite3.OperationalError('interrupted')])
def test_interrupt_during_target_scan_archives_stop_without_database_writes(tmp_path, monkeypatch, error):
    database, config = setup(tmp_path)
    before = read(database)
    def interrupted(*args): raise error
    monkeypatch.setattr(st, '_read_targets', interrupted)
    result = st.collect(config, database, fetch=lambda *args: pytest.fail('must not query provider'))
    assert result['status'] == 'interrupted'
    assert result['pending_rows'] == result['attempted'] == 0
    assert result['writes_database'] is False
    plan = json.loads(open(result['plan_file']).read())
    assert plan['stop_phase'] == 'read_only_target_scan'
    assert plan['operations'] == []
    assert read(database) == before


def test_reviewed_apply_changes_only_st_and_has_full_backup_and_reverse_cas(tmp_path):
    database, config = setup(tmp_path)
    before = read(database)
    collected = st.collect(config, database, fetch=lambda task, *_: response(task))
    assert st.apply_plan(collected["plan_file"], config=config)["pending_rows"] == 2
    assert read(database) == before
    result = st.apply_plan(collected["plan_file"], apply=True, config=config)
    assert result["changed_rows"] == 2
    backup = json.loads(open(result["backup_file"]).read())
    assert backup["state"] == "committed"
    assert len(backup["changes"]) == 2
    after = read(database)
    for old, new in zip(before, after):
        assert {k: v for k, v in old.items() if k != "is_st"} == {k: v for k, v in new.items() if k != "is_st"}
        if old["is_st"] is not None:
            assert old == new
    assert st.apply_plan(collected["plan_file"], apply=True, config=config)["already_done"] == 2
    assert st.apply_plan(result["backup_file"], apply=True, rollback=True, config=config)["changed_rows"] == 2
    assert read(database) == before


def test_any_changed_original_row_aborts_whole_batch(tmp_path):
    database, config = setup(tmp_path)
    result = st.collect(config, database, fetch=lambda task, *_: response(task))
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE daily_bar SET close=10.5 WHERE date='2025-04-30' AND adjust='qfq'")
    before = read(database)
    with pytest.raises(st.MetadataConflict, match="CAS"):
        st.apply_plan(result["plan_file"], apply=True, config=config)
    assert read(database) == before
    assert not list((tmp_path / "output").glob("*/backup_*"))


def test_mutated_response_refuses_apply(tmp_path):
    database, config = setup(tmp_path)
    result = st.collect(config, database, fetch=lambda task, *_: response(task))
    plan = json.loads(open(result["plan_file"]).read())
    from pathlib import Path
    Path(plan["operations"][0]["evidence"]["response_file"]).write_text("changed")
    with pytest.raises(st.MetadataConflict, match="SHA256"):
        st.apply_plan(result["plan_file"], apply=True, config=config)
    assert all(row["is_st"] in (None, 0) for row in read(database))


@pytest.mark.parametrize("mutation", ["wrong_code", "outside_date", "duplicate", "invalid_flag", "wrong_fields"])
def test_response_validation_is_closed(mutation):
    task = {"code": "600001.SH", "start_date": "2025-04-28", "end_date": "2025-04-30"}
    payload = {"fields": st._FIELDS, "rows": [["2025-04-28", "sh.600001", "0", "1"]]}
    if mutation == "wrong_code":
        payload["rows"][0][1] = "sh.600002"
    elif mutation == "outside_date":
        payload["rows"][0][0] = "2025-05-01"
    elif mutation == "duplicate":
        payload["rows"].append(list(payload["rows"][0]))
    elif mutation == "invalid_flag":
        payload["rows"][0][2] = "False"
    else:
        payload["fields"] = ["date", "code", "isST"]
    with pytest.raises(st.MetadataConflict):
        st.parse_response((st._MARKER + json.dumps(payload)).encode(), task)


def test_blank_flag_stays_unknown_no_cross_date_fill(tmp_path):
    database, config = setup(tmp_path)
    result = st.collect(config, database, fetch=lambda task, *_: response(task, {"2025-04-28": ""}))
    plan = json.loads(open(result["plan_file"]).read())
    assert result["pending_rows"] == 0
    assert plan["requests"][0]["unmatched_unknown_rows"] == 2
    assert read(database)[0]["is_st"] is None


def test_failed_queries_rotate_across_runs_and_wrap(tmp_path):
    database, config = setup(tmp_path, [(f"60000{i}.SH", "2025-04-28", None, "qfq") for i in range(1, 4)])
    config["batch_symbols"] = 1
    config["circuit_breaker"]["failure_threshold"] = 10
    attempted = []
    def fail(task, *_):
        attempted.append(task["code"])
        raise RuntimeError("synthetic network failure")
    for _ in range(4):
        st.collect(config, database, fetch=fail)
    assert attempted == ["600001.SH", "600002.SH", "600003.SH", "600001.SH"]


def test_interrupt_checkpoints_before_sdk_and_resumes_next_task(tmp_path):
    database, config = setup(tmp_path, [(f"60000{i}.SH", "2025-04-28", None, "qfq") for i in range(1, 3)])
    config["batch_symbols"] = 1
    def interrupt(*_):
        raise KeyboardInterrupt()
    assert st.collect(config, database, fetch=interrupt)["status"] == "interrupted"
    seen = []
    st.collect(config, database, fetch=lambda task, *_: seen.append(task["code"]) or response(task))
    assert seen == ["600002.SH"]


def test_circuit_stops_batch_and_persists_cooldown(tmp_path):
    database, config = setup(tmp_path, [(f"60000{i}.SH", "2025-04-28", None, "qfq") for i in range(1, 5)])
    attempted = []
    def fail(task, *_):
        attempted.append(task["code"])
        raise TimeoutError("synthetic timeout")
    result = st.collect(config, database, fetch=fail)
    assert result["status"] == "circuit_open" and len(attempted) == 2
    assert st.collect(config, database, fetch=fail)["status"] == "circuit_open"
    assert len(attempted) == 2


def test_sdk_child_is_killed_on_timeout(monkeypatch):
    class Child:
        def __init__(self): self.killed = False
        def communicate(self, timeout=None):
            if not self.killed:
                raise subprocess.TimeoutExpired("synthetic", timeout)
            return b"", b""
        def poll(self): return None if not self.killed else -9
        def kill(self): self.killed = True
    child = Child()
    monkeypatch.setattr(st.subprocess, "Popen", lambda *args, **kwargs: child)
    with pytest.raises(subprocess.TimeoutExpired):
        st.download({"code": "600001.SH"}, .01, {"socket_timeout_s": .005})
    assert child.killed


def test_long_ranges_split_bounded_windows_without_repeating_cursor(tmp_path):
    _, config = setup(tmp_path)
    config["maximum_window_days"] = 3
    keys = [("600001.SH", "qfq", day) for day in ("2025-04-01", "2025-04-02", "2025-04-10")]
    tasks = st._tasks(keys, [], config)
    assert [(task["start_date"], task["end_date"]) for task in tasks] == [("2025-04-01", "2025-04-02"), ("2025-04-10", "2025-04-10")]
    assert st._tasks(keys, tasks[0]["last_key"], config)[0]["start_date"] == "2025-04-10"


def test_unverified_market_and_nonpositive_budgets_are_rejected(tmp_path):
    _, config = setup(tmp_path)
    invalid = copy.deepcopy(config)
    invalid["supported_markets"].append("BJ")
    with pytest.raises(ValueError): st._validate(invalid)
    invalid = copy.deepcopy(config)
    invalid["run_budget_s"] = 0
    with pytest.raises(ValueError): st._validate(invalid)


@pytest.mark.parametrize("trigger_sql", [
    "UPDATE daily_bar SET close=999 WHERE code=NEW.code",
    "INSERT INTO hidden_audit VALUES('modified')",
    "DELETE FROM hidden_audit",
])
def test_sqlite_authorizer_refuses_trigger_side_effects_atomically(tmp_path, trigger_sql):
    database, config = setup(tmp_path)
    result = st.collect(config, database, fetch=lambda task, *_: response(task))
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE hidden_audit(note TEXT)")
        connection.execute("INSERT INTO hidden_audit VALUES('original')")
        connection.execute("CREATE TRIGGER hidden_write AFTER UPDATE OF is_st ON daily_bar BEGIN " + trigger_sql + "; END")
    before = read(database)
    with pytest.raises(sqlite3.DatabaseError, match="authorized"):
        st.apply_plan(result["plan_file"], apply=True, config=config)
    assert read(database) == before
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT * FROM hidden_audit").fetchall() == [("original",)]


def test_blacklist_opens_circuit_after_one_request(tmp_path):
    database, config = setup(tmp_path, [(f"60000{i}.SH", "2025-04-28", None, "qfq") for i in range(1, 4)])
    attempted = []
    def blacklisted(task, *_):
        attempted.append(task["code"])
        raise RuntimeError("服务器提示：黑名单 blacklisted")
    assert st.collect(config, database, fetch=blacklisted)["status"] == "circuit_open"
    assert len(attempted) == 1


def test_status_is_read_only_and_returns_no_original_rows_or_responses(tmp_path, monkeypatch):
    database, config = setup(tmp_path)
    collected = st.collect(config, database, fetch=lambda task, *_: response(task))
    result = st.apply_plan(collected["plan_file"], config=config, apply=True)
    def forbidden(*args, **kwargs):
        raise AssertionError("status must not open a database")
    monkeypatch.setattr(st.sqlite3, "connect", forbidden)
    public = st.status(config)
    assert public["latest_plan"]["pending_rows"] == 0
    assert public["latest_backup"]["committed"]
    assert public["latest_backup"]["changed_rows"] == 2
    serialized = json.dumps(public)
    assert '"original"' not in serialized and '"close"' not in serialized
    assert '"operations"' not in serialized and '"response_file"' not in serialized
    assert public["source"] == "baostock" and public["coverage_gaps"]
    assert result["backup_file"] == public["latest_backup"]["path"]


def test_status_empty_and_rolled_back_plans_remain_explicit(tmp_path):
    database, config = setup(tmp_path)
    assert st.status(config)["latest_plan"] is None
    collected = st.collect(config, database, fetch=lambda task, *_: response(task))
    assert st.status(config)["latest_plan"]["pending_rows"] == 2
    applied = st.apply_plan(collected["plan_file"], config=config, apply=True)
    st.apply_plan(applied["backup_file"], config=config, apply=True, rollback=True)
    public = st.status(config)
    assert public["latest_plan"]["pending_rows"] == 2
    assert public["latest_backup"]["mode"] == "rollback"
