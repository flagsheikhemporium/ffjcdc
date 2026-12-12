"""审阅证据计划后，仅以精确CAS修复pct_chg；备份、整批事务及反向CAS可回滚。

用法：python -m data.repair_pct_chg --plan output/pct_chg_repair_plan_*.json
      python -m data.repair_pct_chg --plan <plan.json> --apply
      python -m data.repair_pct_chg --rollback <backup.json> --apply

缺省仅预览。禁止改价格/交易状态；不重算全库或跨源拼接前复权价格。
"""
import argparse
import hashlib
import json
import math
import os
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path


_KEY = ("code", "date", "adjust")


class RepairConflict(ValueError):
    """计划、证据或现有行已不一致；整批不能执行。"""


def _read_json(path):
    raw = Path(path).read_bytes()
    return json.loads(raw), hashlib.sha256(raw).hexdigest()


def _write_record(path, record):
    # 先原子落盘并fsync，再执行报价更新；备份失败时不得写数据库。
    temp = path.with_name(path.name + ".tmp")
    with temp.open("x", encoding="utf-8") as stream:
        json.dump(record, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)


def _where(original):
    if any(not isinstance(key, str) or not key.replace("_", "").isalnum() for key in original):
        raise RepairConflict("原行包含非法字段")
    return " AND ".join(f'"{key}" IS ?' for key in original), tuple(original.values())


def _desired(row, proof):
    close, preclose = row.get("close"), row.get("preclose")
    if not all(isinstance(v, (int, float)) and math.isfinite(v) and v > 0 for v in (close, preclose)):
        raise RepairConflict("价格必须为正数且有限；不能修补零报价/停牌记录")
    result = (close / preclose - 1) * 100
    reference = proof.get("source_return_pct")
    tolerance = proof.get("source_return_tolerance_pp")
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (reference, tolerance)) or tolerance < 0:
        raise RepairConflict("缺独立来源收益率或有效核验容差")
    if not math.isfinite(result) or abs(result-reference) > tolerance:
        raise RepairConflict("缓存价格推导值与已核验独立来源不一致")
    hashes = [v for k, v in proof.items() if k.endswith("response_sha256")]
    if not proof.get("source_urls") or not hashes or any(
            not isinstance(v, str) or len(v) != 64 or any(c not in "0123456789abcdef" for c in v) for v in hashes):
        raise RepairConflict("缺来源URL及原始响应SHA256")
    return result


def _operations(plan):
    if plan.get("schema_version") != 1 or not plan.get("repairs"):
        raise RepairConflict("修复计划格式无效或没有修复项")
    review_path, review_hash = plan.get("review_file"), plan.get("review_sha256")
    if not review_path or _read_json(review_path)[1] != review_hash:
        raise RepairConflict("原始核验报告SHA256不匹配")
    operations, keys = [], set()
    for repair in plan["repairs"]:
        original, key = repair.get("original") or {}, repair.get("key") or {}
        if repair.get("method") != "close_preclose_percent" or "pct_chg" not in original:
            raise RepairConflict("仅支持审阅后的pct_chg修复")
        identity = tuple(original.get(k) for k in _KEY)
        if not all(identity) or key != {k: original[k] for k in _KEY} or identity in keys:
            raise RepairConflict("主键缺失、重复或与原行不一致")
        keys.add(identity)
        operations.append({"original": original, "new_pct_chg": _desired(original, repair.get("evidence") or {}),
                           "evidence": repair["evidence"]})
    return operations


def _transact(database, operations, *, apply, backup_dir, source, rollback=False):
    db = Path(database).resolve()
    # mode=rw不能创建不存在的数据库；预览用ro，不取得写锁。
    con = sqlite3.connect(db.as_uri() + ("?mode=rw" if apply else "?mode=ro"), uri=True, timeout=20)
    con.row_factory = sqlite3.Row
    backup_path = None
    try:
        con.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        columns = {row[1] for row in con.execute("PRAGMA table_info(daily_bar)")}
        changes, already_done = [], []
        for operation in operations:
            original = operation["original"]
            if set(original) != columns:
                raise RepairConflict("计划必须备份并匹配daily_bar完整原行及表结构")
            current = con.execute("SELECT * FROM daily_bar WHERE code=? AND date=? AND adjust=?",
                                  tuple(original[k] for k in _KEY)).fetchone()
            if current is None:
                raise RepairConflict(f"目标行不存在: {[original[k] for k in _KEY]}")
            current = dict(current)
            before = dict(original)
            after = dict(original, pct_chg=operation["new_pct_chg"])
            if rollback:
                before, after = after, before
            if current == after:
                already_done.append({k: original[k] for k in _KEY})
            elif current == before:
                changes.append({"before": before, "after": after, "evidence": operation["evidence"]})
            else:
                raise RepairConflict(f"CAS冲突，原行已变化: {[original[k] for k in _KEY]}")
        result = {"mode": "rollback" if rollback else "repair", "applied": bool(apply),
                  "changed_rows": len(changes) if apply else 0, "pending_rows": 0 if apply else len(changes),
                  "already_done": already_done, "database": str(db)}
        if not apply or not changes:
            con.rollback()
            return result
        directory = Path(backup_dir).resolve()
        directory.mkdir(parents=True, exist_ok=True)
        backup_path = directory / ("pct_chg_" + result["mode"] + "_" +
                                   datetime.now().strftime("%Y%m%d_%H%M%S_%f") + "_" + uuid.uuid4().hex + ".json")
        record = {"schema_version": 1, "prepared_at": datetime.now().astimezone().isoformat(),
                  "private_market_data_evidence": True, "do_not_publish": True,
                  "database": str(db), "state": "prepared", "source": source, "changes": changes,
                  "operations": operations, "mode": result["mode"]}
        _write_record(backup_path, record)
        for change in changes:
            where, args = _where(change["before"])
            cursor = con.execute("UPDATE daily_bar SET pct_chg=? WHERE " + where,
                                 (change["after"]["pct_chg"], *args))
            if cursor.rowcount != 1:
                raise RepairConflict("UPDATE的精确CAS未命中唯一行")
        con.commit()
        # 若进程在commit与结果落盘之间退出，prepared备份仍含完整原行/目标值，
        # 再次运行会通过精确行比较恢复幂等结果。
        record["state"] = "committed"
        record["committed_at"] = datetime.now().astimezone().isoformat()
        try:
            _write_record(backup_path, record)
        except OSError:
            result["backup_state"] = "prepared; database committed; verify by rerunning the plan"
        result["backup"] = str(backup_path)
        return result
    except Exception:
        con.rollback()
        if backup_path and backup_path.exists():
            record["state"] = "rolled_back"
            _write_record(backup_path, record)
        raise
    finally:
        con.close()


def repair(plan_path, *, apply=False, backup_dir=None):
    plan_path = Path(plan_path).resolve()
    plan, digest = _read_json(plan_path)
    operations = _operations(plan)
    return _transact(plan["database"], operations, apply=apply,
                     backup_dir=backup_dir or plan_path.parent,
                     source={"plan_file": str(plan_path), "plan_sha256": digest}, rollback=False)


def rollback(backup_path, *, apply=False, backup_dir=None):
    backup_path = Path(backup_path).resolve()
    backup, digest = _read_json(backup_path)
    if backup.get("schema_version") != 1 or backup.get("mode") != "repair" or not backup.get("operations"):
        raise RepairConflict("仅支持原始repair备份的反向CAS")
    return _transact(backup["database"], backup["operations"], apply=apply,
                     backup_dir=backup_dir or backup_path.parent,
                     source={"repair_backup": str(backup_path), "repair_backup_sha256": digest}, rollback=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--plan")
    action.add_argument("--rollback")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    result = repair(args.plan, apply=args.apply) if args.plan else rollback(args.rollback, apply=args.apply)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
