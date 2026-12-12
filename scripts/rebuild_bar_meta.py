# -*- coding: utf-8 -*-
"""Audit/rebuild only bar_meta; save a reversible metadata backup before writing.

Examples:
  python scripts/rebuild_bar_meta.py                 # read-only audit
  python scripts/rebuild_bar_meta.py --apply         # transactional rebuild
  python scripts/rebuild_bar_meta.py --rollback backups/bar_meta_....json
"""
import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from data.cache import DEFAULT_DB
from data.pipeline_runtime import atomic_json, process_lock

COLUMNS = ("code", "adjust", "start_date", "end_date", "rows", "updated_at")


def actual_metadata(connection):
    return connection.execute(
        "SELECT code,adjust,MIN(date),MAX(date),COUNT(*) FROM daily_bar GROUP BY code,adjust").fetchall()


def audit_connection(connection, actual=None):
    actual = actual if actual is not None else actual_metadata(connection)
    stored = connection.execute("SELECT code,adjust,start_date,end_date,rows FROM bar_meta").fetchall()
    expected = {(row[0], row[1]): tuple(row[2:]) for row in actual}
    metadata = {(row[0], row[1]): tuple(row[2:]) for row in stored}
    shared = set(expected) & set(metadata)
    return {"actual_groups": len(expected), "meta_groups": len(metadata),
            "missing": len(set(expected) - set(metadata)), "orphan": len(set(metadata) - set(expected)),
            "stale_bounds": sum(expected[key][:2] != metadata[key][:2] for key in shared),
            "stale_counts": sum(expected[key][2] != metadata[key][2] for key in shared),
            "drift_groups": sum(expected.get(key) != metadata.get(key) for key in set(expected) | set(metadata)),
            "daily_bar_rows": sum(row[4] for row in actual)}


def quote_signature(connection):
    """In addition to the authorizer, verify quote aggregates before committing."""
    return list(connection.execute(
        "SELECT COUNT(*),MIN(date),MAX(date),SUM(open),SUM(high),SUM(low),SUM(close),"
        "SUM(preclose),SUM(volume),SUM(amount),SUM(turn),SUM(pct_chg),COUNT(is_st),SUM(is_st) FROM daily_bar").fetchone())


def _rows_digest(rows):
    payload = json.dumps(rows, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _metadata_only(action, table, argument, database, trigger):
    if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
        return sqlite3.SQLITE_OK if database == "main" and table == "bar_meta" else sqlite3.SQLITE_DENY
    forbidden = (sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_CREATE_TRIGGER,
                 sqlite3.SQLITE_CREATE_VIEW, sqlite3.SQLITE_DROP_INDEX, sqlite3.SQLITE_DROP_TABLE,
                 sqlite3.SQLITE_DROP_TRIGGER, sqlite3.SQLITE_DROP_VIEW, sqlite3.SQLITE_ALTER_TABLE,
                 sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH)
    return sqlite3.SQLITE_DENY if action in forbidden else sqlite3.SQLITE_OK


def audit_database(db_path):
    path = Path(db_path).resolve()
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as connection:
        return audit_connection(connection)


def rebuild_metadata(db_path, backup_dir=None, restore_from=None):
    """All quote writes/DDL are denied even if an unexpected trigger attempts one."""
    path = Path(db_path).resolve()
    backup_dir = Path(backup_dir or BASE / "backups")
    restore = None
    if restore_from:
        restore = json.loads(Path(restore_from).read_text(encoding="utf-8"))
        if Path(restore["db_path"]).resolve() != path:
            raise ValueError("备份数据库路径不匹配，拒绝跨库恢复")
        if restore.get("columns") != list(COLUMNS) or _rows_digest(restore["rows"]) != restore.get("rows_sha256"):
            raise ValueError("元信息备份格式或摘要不匹配")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup_path = backup_dir / f"bar_meta_{stamp}.json"
    with process_lock(path.with_name(path.name + ".bar_meta_rebuild.lock")):
        connection = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=30)
        try:
            connection.set_authorizer(_metadata_only)
            connection.execute("BEGIN IMMEDIATE")
            actual = actual_metadata(connection)
            before = audit_connection(connection, actual)
            signature_before = quote_signature(connection)
            old_rows = connection.execute("SELECT " + ",".join(COLUMNS) + " FROM bar_meta ORDER BY code,adjust").fetchall()
            backup = {"version": 1, "db_path": str(path), "columns": list(COLUMNS),
                      "created_at": datetime.now().isoformat(timespec="seconds"),
                      "rows": old_rows, "rows_sha256": _rows_digest(old_rows),
                      "daily_bar_signature": signature_before, "audit": before}
            atomic_json(backup_path, backup)
            connection.execute("DELETE FROM bar_meta")
            if restore is not None:
                new_rows = restore["rows"]
            else:
                updated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                new_rows = [(*row, updated_at) for row in actual]
            connection.executemany("INSERT INTO bar_meta(" + ",".join(COLUMNS) + ") VALUES(?,?,?,?,?,?)", new_rows)
            after = audit_connection(connection, actual)
            signature_after = quote_signature(connection)
            if signature_after != signature_before:
                raise RuntimeError("行情摘要发生变化，已回滚元信息事务")
            if restore is None and after["drift_groups"]:
                raise RuntimeError("元信息仍有漂移，已回滚")
            connection.commit()
            return {"status": "restored" if restore is not None else "rebuilt", "db_path": str(path),
                    "backup_path": str(backup_path), "restore_from": str(restore_from) if restore_from else None,
                    "before": before, "after": after, "quote_signature_before": signature_before,
                    "quote_signature_after": signature_after, "quote_writes_denied": True,
                    "finished_at": datetime.now().isoformat(timespec="seconds")}
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true")
    action.add_argument("--rollback", type=Path)
    parser.add_argument("--backup-dir", type=Path, default=BASE / "backups")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)
    if not args.apply and not args.rollback:
        print(json.dumps(audit_database(args.db), ensure_ascii=False))
        return 0
    result = rebuild_metadata(args.db, args.backup_dir, restore_from=args.rollback)
    report_path = args.report or BASE / "output" / f"bar_meta_rebuild_{datetime.now():%Y%m%d_%H%M%S_%f}.json"
    atomic_json(report_path, result)
    print(json.dumps({**result, "report_path": str(report_path)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
