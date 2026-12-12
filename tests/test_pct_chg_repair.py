# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""行情定点修复必须可回滚、CAS不覆盖并发改动、重复执行不二次写入。"""
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from data.cache import _SCHEMA
from data.repair_pct_chg import RepairConflict, repair, rollback


def _plan(tmp_path, count=2):
    path = tmp_path / "bars.db"
    with sqlite3.connect(path) as con:
        con.executescript(_SCHEMA)
        for i in range(count):
            con.execute("INSERT INTO daily_bar VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (f"TEST{i}", "2020-11-02", 11, 12, 10, 11, 10, 100, 1100, 1, 0, 0, "qfq", "synthetic"))
    original = _rows(path)
    review = tmp_path / "review.json"
    review.write_text('{"synthetic":true}', encoding="utf-8")
    plan = {"schema_version": 1, "database": str(path), "review_file": str(review),
            "review_sha256": hashlib.sha256(review.read_bytes()).hexdigest(), "repairs": [
                {"key": {k: row[k] for k in ("code", "date", "adjust")}, "original": row,
                 "method": "close_preclose_percent", "evidence": {
                     "source_urls": ["https://example.invalid/synthetic"],
                     "source_response_sha256": hashlib.sha256(b"synthetic").hexdigest(),
                     "source_return_pct": 10, "source_return_tolerance_pp": 1e-9}}
                for row in original]}
    plan_file = tmp_path / "plan.json"
    _write(plan_file, plan)
    return path, plan_file, original


def _rows(path):
    with sqlite3.connect(path) as con:
        con.row_factory = sqlite3.Row
        return [dict(row) for row in con.execute("SELECT * FROM daily_bar ORDER BY code")]


def _write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def test_repair_is_preview_by_default_and_changes_only_pct_with_original_backup(tmp_path):
    path, plan, before = _plan(tmp_path)
    preview = repair(plan)
    assert preview["changed_rows"] == 0 and preview["pending_rows"] == 2
    assert _rows(path) == before
    assert not list(tmp_path.glob("pct_chg_repair_*.json"))

    result = repair(plan, apply=True)
    assert result["changed_rows"] == 2
    after = _rows(path)
    for new, old in zip(after, before):
        assert new["pct_chg"] == pytest.approx(10)
        assert {k: v for k, v in new.items() if k != "pct_chg"} == {k: v for k, v in old.items() if k != "pct_chg"}
    backup = json.loads(Path(result["backup"]).read_text())
    assert backup["state"] == "committed"
    assert [c["before"] for c in backup["changes"]] == before
    assert backup["source"]["plan_sha256"] == hashlib.sha256(plan.read_bytes()).hexdigest()
    assert all(c["evidence"]["source_response_sha256"] for c in backup["changes"])


def test_repair_and_reverse_cas_are_idempotent(tmp_path):
    path, plan, before = _plan(tmp_path)
    applied = repair(plan, apply=True)
    again = repair(plan, apply=True)
    assert again["changed_rows"] == 0
    assert len(again["already_done"]) == 2
    assert "backup" not in again
    preview = rollback(applied["backup"])
    assert preview["pending_rows"] == 2
    assert _rows(path) != before
    reverted = rollback(applied["backup"], apply=True)
    assert reverted["changed_rows"] == 2
    assert _rows(path) == before
    assert rollback(applied["backup"], apply=True)["changed_rows"] == 0


@pytest.mark.parametrize("column,value", [("close", 12), ("source", "changed"), ("pct_chg", 3)])
def test_cas_conflict_refuses_entire_batch(tmp_path, column, value):
    path, plan, _ = _plan(tmp_path)
    with sqlite3.connect(path) as con:
        con.execute(f'UPDATE daily_bar SET "{column}"=? WHERE code=?', (value, "TEST1"))
    before = _rows(path)
    with pytest.raises(RepairConflict, match="CAS冲突"):
        repair(plan, apply=True)
    assert _rows(path) == before
    assert not list(tmp_path.glob("pct_chg_repair_*.json"))


def test_mid_transaction_failure_rolls_back_all_updates_and_preserves_backup(tmp_path):
    path, plan, before = _plan(tmp_path)
    with sqlite3.connect(path) as con:
        con.execute("""CREATE TRIGGER reject_second BEFORE UPDATE ON daily_bar
            WHEN OLD.code='TEST1' BEGIN SELECT RAISE(ABORT,'synthetic rejection'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="synthetic rejection"):
        repair(plan, apply=True)
    assert _rows(path) == before
    backups = list(tmp_path.glob("pct_chg_repair_*.json"))
    assert len(backups) == 1
    backup = json.loads(backups[0].read_text())
    assert backup["state"] == "rolled_back"
    assert [change["before"] for change in backup["changes"]] == before


def test_backup_write_failure_prevents_database_updates(tmp_path, monkeypatch):
    import data.repair_pct_chg as module
    path, plan, before = _plan(tmp_path)
    def fail(*args):
        raise OSError("synthetic backup unavailable")
    monkeypatch.setattr(module, "_write_record", fail)
    with pytest.raises(OSError, match="backup unavailable"):
        repair(plan, apply=True)
    assert _rows(path) == before


def test_review_tampering_or_missing_source_proof_prevents_updates(tmp_path):
    path, plan_path, before = _plan(tmp_path)
    plan = json.loads(plan_path.read_text())
    plan["repairs"][0]["evidence"].pop("source_response_sha256")
    _write(plan_path, plan)
    with pytest.raises(RepairConflict, match="来源URL"):
        repair(plan_path, apply=True)
    assert _rows(path) == before
    review = Path(plan["review_file"])
    review.write_text("{}", encoding="utf-8")
    with pytest.raises(RepairConflict, match="报告SHA256"):
        repair(plan_path, apply=True)
    assert _rows(path) == before


def test_rollback_does_not_overwrite_subsequent_price_change(tmp_path):
    path, plan, _ = _plan(tmp_path)
    result = repair(plan, apply=True)
    with sqlite3.connect(path) as con:
        con.execute("UPDATE daily_bar SET close=12 WHERE code='TEST1'")
    before = _rows(path)
    with pytest.raises(RepairConflict, match="CAS冲突"):
        rollback(result["backup"], apply=True)
    assert _rows(path) == before


def test_no_quote_can_be_repaired_without_matching_verified_return(tmp_path):
    path, plan_path, before = _plan(tmp_path)
    plan = json.loads(plan_path.read_text())
    plan["repairs"][0]["evidence"]["source_return_pct"] = 11
    _write(plan_path, plan)
    with pytest.raises(RepairConflict, match="独立来源不一致"):
        repair(plan_path, apply=True)
    assert _rows(path) == before


def test_missing_database_cannot_be_created_by_repair(tmp_path):
    path, plan_path, _ = _plan(tmp_path)
    path.unlink()
    with pytest.raises(sqlite3.OperationalError):
        repair(plan_path, apply=True)
    assert not path.exists()
