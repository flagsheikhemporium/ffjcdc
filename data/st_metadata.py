"""Bounded historical ST metadata acquisition and reviewed NULL-only CAS repair.

python -m data.st_metadata --dry-run
python -m data.st_metadata --apply-plan <printed-plan.json>  # writes is_st only
python -m data.st_metadata --rollback <printed-backup.json>

Plans, responses and full original rows are private local evidence, not release data.
"""
import argparse
import hashlib
import json
import math
import os
import sqlite3
import subprocess
import sys
import time
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

from data.config import BASE, load_config, resolve_cache_dir
from data.pipeline_runtime import PipelineBusy, atomic_json, process_lock

_FIELDS = ["date", "code", "isST", "tradestatus"]
_MARKER = "ST_METADATA_RESULT="
_KEY = ("code", "date", "adjust")


class MetadataConflict(ValueError):
    pass


def _path(value):
    path = Path(value)
    return path if path.is_absolute() else BASE / path


def _iso(value):
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("日期必须为YYYY-MM-DD")
    return parsed


def _bs_code(code):
    parts = code.split(".")
    if len(parts) != 2 or len(parts[0]) != 6 or not parts[0].isdigit() or parts[1] not in {"SH", "SZ"}:
        raise ValueError("Baostock历史ST仅支持明确的SH/SZ证券代码")
    return parts[1].lower() + "." + parts[0]


def _validate(config):
    if (config.get("source") != "baostock" or not config["supported_markets"] or
            not set(config["supported_markets"]).issubset({"SH", "SZ"})):
        raise ValueError("未验证的ST来源或市场")
    for field in ("batch_symbols", "maximum_window_days", "maximum_scan_rows", "run_budget_s",
                  "request_timeout_s", "socket_timeout_s", "database_timeout_s", "maximum_response_bytes"):
        value = config[field]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError("无效的ST下载预算: " + field)
    for field in ("batch_symbols", "maximum_window_days", "maximum_scan_rows"):
        if int(config[field]) != config[field]:
            raise ValueError("ST数量上限必须为整数")
    circuit = config["circuit_breaker"]
    if int(circuit["failure_threshold"]) < 1 or not math.isfinite(float(circuit["cooldown_s"])) or float(circuit["cooldown_s"]) <= 0:
        raise ValueError("无效的ST熔断配置")
    if not math.isfinite(float(config["minimum_interval_s"])) or float(config["minimum_interval_s"]) < 0:
        raise ValueError("无效的请求间隔")
    start = _iso(config["start_date"])
    end = _iso(config["end_date"]) if config.get("end_date") else date.today()
    if end < start or end > date.today():
        raise ValueError("ST请求区间无效或含未来日期")
    return start.isoformat(), end.isoformat()


def _worker(task, socket_timeout):
    # An isolated SDK process avoids global socket/login state and can be killed.
    import socket
    socket.setdefaulttimeout(socket_timeout)
    import baostock as bs
    logged_in = False
    try:
        login = bs.login()
        if login.error_code != "0":
            raise RuntimeError("Baostock登录失败: " + login.error_msg)
        logged_in = True
        result = bs.query_history_k_data_plus(
            _bs_code(task["code"]), ",".join(_FIELDS), start_date=task["start_date"],
            end_date=task["end_date"], frequency="d", adjustflag="3")
        if result.error_code != "0":
            raise RuntimeError("Baostock历史ST查询失败: " + result.error_msg)
        rows = []
        while result.error_code == "0" and result.next():
            rows.append(result.get_row_data())
        if result.error_code != "0":
            raise RuntimeError("Baostock结果分页失败: " + result.error_msg)
        print(_MARKER + json.dumps({"fields": result.fields, "rows": rows}), flush=True)
    finally:
        if logged_in:
            bs.logout()


def download(task, timeout, config):
    command = [sys.executable, "-B", "-m", "data.st_metadata", "--worker",
               json.dumps(task), "--socket-timeout", str(config["socket_timeout_s"])]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=BASE)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
        if process.returncode:
            raise RuntimeError((stdout + stderr).decode(errors="replace")[-1500:])
        return stdout
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()


def parse_response(raw, task):
    lines = [line[len(_MARKER):] for line in raw.decode("utf-8").splitlines() if line.startswith(_MARKER)]
    if len(lines) != 1:
        raise MetadataConflict("历史ST响应缺失或重复结果块")
    payload = json.loads(lines[0])
    if payload.get("fields") != _FIELDS or not isinstance(payload.get("rows"), list):
        raise MetadataConflict("历史ST响应字段不匹配")
    result = {}
    left, right = _iso(task["start_date"]), _iso(task["end_date"])
    for row in payload["rows"]:
        if not isinstance(row, list) or len(row) != len(_FIELDS):
            raise MetadataConflict("历史ST响应行格式异常")
        day, code, flag, trade_status = row
        if code != _bs_code(task["code"]) or not left <= _iso(day) <= right or day in result:
            raise MetadataConflict("历史ST响应代码、日期或唯一性不匹配")
        if flag not in ("0", "1", "") or trade_status not in ("0", "1", ""):
            raise MetadataConflict("历史ST响应标记不合法")
        result[day] = int(flag) if flag else None
    return result


def _read_targets(database, config, start, end, deadline):
    connection = sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True,
                                 timeout=min(float(config["database_timeout_s"]), max(.01, deadline-time.monotonic())))
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 10000)
        rows = connection.execute(
            "SELECT code,adjust,date FROM daily_bar WHERE is_st IS NULL AND adjust=? AND date BETWEEN ? AND ? "
            "ORDER BY code,adjust,date LIMIT ?", (config["adjust"], start, end, int(config["maximum_scan_rows"])+1)).fetchall()
        if len(rows) > int(config["maximum_scan_rows"]):
            raise ValueError("ST待补扫描超过配置上限，缩小日期区间后重试")
        return [tuple(row) for row in rows if str(row[0]).split(".")[-1] in config["supported_markets"]]
    finally:
        connection.close()


def _tasks(keys, cursor, config):
    groups = defaultdict(list)
    for code, adjust, day in keys:
        groups[(code, adjust)].append(day)
    tasks = []
    for (code, adjust), days in groups.items():
        left = 0
        while left < len(days):
            end = (_iso(days[left]) + timedelta(days=int(config["maximum_window_days"])-1)).isoformat()
            right = left
            while right + 1 < len(days) and days[right+1] <= end:
                right += 1
            last = (code, adjust, days[right])
            tasks.append({"code": code, "adjust": adjust, "start_date": days[left], "end_date": days[right],
                          "last_key": list(last)})
            left = right + 1
    cursor = tuple(cursor or ())
    # A failed task advances too; after the tail, failures are retried next cycle.
    later = [task for task in tasks if tuple(task["last_key"]) > cursor]
    ordered = later + [task for task in tasks if tuple(task["last_key"]) <= cursor]
    return ordered[:int(config["batch_symbols"])]


def collect(config=None, database=None, *, fetch=None):
    config = config or load_config("st_metadata", strict=True)
    if fetch is None and config.get("reuse_session", False):
        from data.st_session import SessionFetcher
        with SessionFetcher(config) as session:
            return collect(config, database, fetch=session)
    fetch = fetch or download
    start, end = _validate(config)
    database = Path(database or Path(resolve_cache_dir()) / "bars.db").resolve()
    output = _path(config["output_dir"])
    checkpoint_path = _path(config["checkpoint_file"])
    started = time.monotonic()
    deadline = started + float(config["run_budget_s"])
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f") + "_" + uuid.uuid4().hex[:8]
    directory = output / run_id
    directory.mkdir(parents=True, exist_ok=False)
    plan_path = directory / "plan.json"
    plan = {"schema_version": 1, "kind": "historical_st_null_only", "database": str(database),
            "source": config["source"], "created_at": datetime.now().astimezone().isoformat(),
            "private_market_data_evidence": True, "do_not_publish": True, "operations": [],
            "query_start": start, "query_end": end, "requests": [], "status": "running"}
    checkpoint = {}
    with process_lock(_path(config["pipeline_lock"])):
        try:
            checkpoint = json.loads(checkpoint_path.read_text())
        except (OSError, ValueError):
            pass
        identity = hashlib.sha256(json.dumps([str(database), config["source"], config["adjust"],
                                               config["supported_markets"], start, config.get("end_date")], sort_keys=True).encode()).hexdigest()
        if checkpoint.get("identity") != identity:
            checkpoint = {"identity": identity, "last_key": [], "failures": 0, "not_before": 0}
        if float(checkpoint.get("not_before", 0)) > time.time():
            plan.update(status="circuit_open", retry_after=checkpoint["not_before"])
            atomic_json(plan_path, plan)
            return {"status": plan["status"], "plan_file": str(plan_path), "pending_rows": 0}
        if checkpoint.get("not_before"):
            checkpoint.update(failures=0, not_before=0)
        try:
            keys = _read_targets(database, config, start, end, deadline)
        except (KeyboardInterrupt, sqlite3.OperationalError) as exc:
            # SQLite can surface SIGINT as OperationalError('interrupted')
            # while scanning. Archive the stop without starting a write plan.
            if isinstance(exc, sqlite3.OperationalError) and str(exc).lower() != 'interrupted':
                raise
            plan.update(status='budget_exhausted' if time.monotonic() >= deadline else 'interrupted',
                        stop_phase='read_only_target_scan', elapsed_seconds=round(time.monotonic()-started, 3))
            atomic_json(plan_path, plan)
            return {'status': plan['status'], 'plan_file': str(plan_path), 'pending_rows': 0,
                    'attempted': 0, 'eligible_unknown_rows': None, 'writes_database': False}
        tasks = _tasks(keys, checkpoint.get("last_key"), config)
        plan.update(eligible_unknown_rows=len(keys), selected_tasks=len(tasks), unsupported_markets=["BJ"])
        connection = sqlite3.connect(database.as_uri()+"?mode=ro", uri=True,
                                     timeout=float(config["database_timeout_s"]))
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 10000)
        try:
            for task in tasks:
                remaining = deadline-time.monotonic()
                if remaining <= 0:
                    plan["status"] = "budget_exhausted"
                    break
                checkpoint["last_key"] = task["last_key"]
                checkpoint["updated_at"] = datetime.now().astimezone().isoformat()
                atomic_json(checkpoint_path, checkpoint)  # survive interruption inside the SDK
                request = {"task": task, "status": "failed"}
                plan["requests"].append(request)
                try:
                    raw = fetch(task, min(float(config["request_timeout_s"]), remaining), config)
                    response_path = directory / (str(len(plan["requests"])) + "_response.txt")
                    # A durable full response precedes any reviewed write plan.
                    with response_path.open("xb") as handle:
                        handle.write(raw)
                        handle.flush()
                        os.fsync(handle.fileno())
                    digest = hashlib.sha256(raw).hexdigest()
                    flags = parse_response(raw, task)
                    connection.execute("PRAGMA busy_timeout=" + str(max(1, int(min(
                        float(config["database_timeout_s"]), max(0, deadline-time.monotonic()))*1000))))
                    originals = connection.execute(
                        "SELECT * FROM daily_bar WHERE code=? AND adjust=? AND is_st IS NULL AND date BETWEEN ? AND ?",
                        (task["code"], task["adjust"], task["start_date"], task["end_date"])).fetchall()
                    for row in originals:
                        original = dict(row)
                        if flags.get(original["date"]) is not None:
                            plan["operations"].append({"original": original, "new_is_st": flags[original["date"]],
                                "evidence": {"response_file": str(response_path), "response_sha256": digest,
                                             "source": config["source"], "task": task}})
                    request.update(status="success", returned_dates=len(flags), known_flags=sum(v is not None for v in flags.values()),
                                   unmatched_unknown_rows=sum(flags.get(row["date"]) is None for row in originals),
                                   response_file=str(response_path), response_sha256=digest)
                    checkpoint.update(failures=0, not_before=0)
                except KeyboardInterrupt:
                    request.update(status="interrupted")
                    plan["status"] = "interrupted"
                    break
                except Exception as exc:
                    request["reason"] = type(exc).__name__ + ": " + str(exc)[-1500:]
                    checkpoint["failures"] += 1
                    stop = any(str(pattern).lower() in request["reason"].lower()
                               for pattern in config["circuit_breaker"].get("stop_error_patterns", []))
                    if stop or checkpoint["failures"] >= int(config["circuit_breaker"]["failure_threshold"]):
                        checkpoint["not_before"] = time.time() + float(config["circuit_breaker"]["cooldown_s"])
                        plan["status"] = "circuit_open"
                finally:
                    atomic_json(checkpoint_path, checkpoint)
                    atomic_json(plan_path, plan)
                if plan["status"] in {"circuit_open", "interrupted"}:
                    break
                delay = min(float(config["minimum_interval_s"]), max(0, deadline-time.monotonic()))
                if delay:
                    time.sleep(delay)
            if plan["status"] == "running":
                plan["status"] = "completed" if all(r["status"] == "success" for r in plan["requests"]) else "partial"
        except KeyboardInterrupt:
            plan["status"] = "interrupted"
        finally:
            connection.close()
            plan["elapsed_seconds"] = round(time.monotonic()-started, 3)
            atomic_json(plan_path, plan)
    return {"status": plan["status"], "plan_file": str(plan_path),
            "plan_sha256": hashlib.sha256(plan_path.read_bytes()).hexdigest(), "pending_rows": len(plan["operations"]),
            "attempted": len(plan["requests"]), "eligible_unknown_rows": len(keys), "writes_database": False}


def _read_plan(path):
    raw = Path(path).read_bytes()
    plan = json.loads(raw)
    if plan.get("schema_version") != 1 or plan.get("kind") != "historical_st_null_only" or plan.get("source") != "baostock":
        raise MetadataConflict("ST审阅计划格式无效")
    seen, responses = set(), {}
    for operation in plan["operations"]:
        original, proof = operation["original"], operation["evidence"]
        key = tuple(original[k] for k in _KEY)
        _bs_code(key[0])
        _iso(key[1])
        if key in seen or original["is_st"] is not None or type(operation["new_is_st"]) is not int or operation["new_is_st"] not in (0, 1):
            raise MetadataConflict("ST计划重复、覆盖已知值或标记无效")
        seen.add(key)
        task = proof["task"]
        if proof.get("source") != "baostock" or task["code"] != key[0] or task["adjust"] != key[2]:
            raise MetadataConflict("ST来源或主键不一致")
        response_key = (proof["response_file"], proof["response_sha256"], json.dumps(task, sort_keys=True))
        if response_key not in responses:
            response = Path(proof["response_file"]).read_bytes()
            if hashlib.sha256(response).hexdigest() != proof["response_sha256"]:
                raise MetadataConflict("ST响应SHA256不匹配")
            responses[response_key] = parse_response(response, task)
        if responses[response_key].get(key[1]) != operation["new_is_st"]:
            raise MetadataConflict("ST目标值缺少精确历史日期响应证据")
    return plan, hashlib.sha256(raw).hexdigest()


def _metadata_authorizer(action, table, column, database, trigger):
    if trigger is not None:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_UPDATE:
        return (sqlite3.SQLITE_OK if (database, table, column) == ("main", "daily_bar", "is_st")
                else sqlite3.SQLITE_DENY)
    if action in {sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION,
                  sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT}:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def apply_plan(plan_path, *, apply=False, config=None, rollback=False):
    config = config or load_config("st_metadata", strict=True)
    plan_path = Path(plan_path).resolve()
    plan, digest = _read_plan(plan_path)
    database = Path(plan["database"]).resolve()
    with process_lock(_path(config["pipeline_lock"])):
        connection = sqlite3.connect(database.as_uri()+("?mode=rw" if apply else "?mode=ro"), uri=True,
                                     timeout=float(config["database_timeout_s"]))
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
            columns = {row[1] for row in connection.execute("PRAGMA table_info(daily_bar)")}
            changes, already = [], 0
            for operation in plan["operations"]:
                before = dict(operation["original"])
                if set(before) != columns or any(not name.replace("_", "").isalnum() for name in before):
                    raise MetadataConflict("ST计划必须包含完整原行及原表结构")
                after = dict(before, is_st=operation["new_is_st"])
                if rollback:
                    before, after = after, before
                row = connection.execute("SELECT * FROM daily_bar WHERE code=? AND date=? AND adjust=?",
                                         tuple(before[k] for k in _KEY)).fetchone()
                current = dict(row) if row else None
                if current == after:
                    already += 1
                elif current == before:
                    changes.append({"before": before, "after": after, "evidence": operation["evidence"]})
                else:
                    raise MetadataConflict("ST精确CAS冲突，拒绝整批写入: " + str(tuple(before[k] for k in _KEY)))
            result = {"pending_rows": len(changes) if not apply else 0, "changed_rows": len(changes) if apply else 0,
                      "already_done": already, "database": str(database), "rollback": rollback, "applied": apply}
            if not apply or not changes:
                connection.rollback()
                return result
            backup_path = plan_path.parent / ("backup_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f") + ".json")
            backup = {**plan, "state": "prepared", "mode": "rollback" if rollback else "repair", "changes": changes,
                      "review_plan": str(plan_path), "review_plan_sha256": digest}
            atomic_json(backup_path, backup)
            # Even an existing trigger must not mutate price/source/other tables.
            connection.set_authorizer(_metadata_authorizer)
            for change in changes:
                original = change["before"]
                where = " AND ".join('"' + name + '" IS ?' for name in original)
                cursor = connection.execute("UPDATE daily_bar SET is_st=? WHERE " + where,
                                            (change["after"]["is_st"], *original.values()))
                if cursor.rowcount != 1:
                    raise MetadataConflict("ST精确CAS未命中唯一原行")
            connection.commit()
            backup["state"] = "committed"
            backup["committed_at"] = datetime.now().astimezone().isoformat()
            try:
                atomic_json(backup_path, backup)
            except OSError:
                result["backup_state"] = "prepared; verify current rows before retry"
            result["backup_file"] = str(backup_path)
            return result
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()


def status(config=None):
    """Read configuration and bounded local evidence summaries; never open bars DB."""
    config = config or load_config("st_metadata", strict=True)
    result = {"source": config.get("source"), "supported_markets": config.get("supported_markets", []),
              "run_budget_s": config.get("run_budget_s"), "request_timeout_s": config.get("request_timeout_s"),
              "batch_symbols": config.get("batch_symbols"), "mode": "explicit_cli", "latest_plan": None,
              "latest_backup": None, "coverage_gaps": ["BJ历史ST尚未验证", "尚未查询及未匹配日期仍为未知"],
              "pending_rows_basis": "本地采集计划及已提交备份；不是实时数据库计数"}
    output = _path(config["output_dir"])
    if not output.is_dir():
        return result
    limit = max(1, int(config.get("status_scan_limit", 100)))
    directories = sorted((path for path in output.iterdir() if path.is_dir()), reverse=True)[:limit]
    for directory in directories:
        path = directory / "plan.json"
        if not path.is_file():
            continue
        try:
            plan = json.loads(path.read_text())
            operations = plan["operations"]
            result["latest_plan"] = {"path": str(path), "status": plan["status"], "created_at": plan["created_at"],
                "eligible_unknown_rows": plan.get("eligible_unknown_rows"), "pending_rows": len(operations),
                "attempted": len(plan.get("requests", [])), "elapsed_seconds": plan.get("elapsed_seconds")}
            applied = set()
            for backup_path in sorted(directory.glob("backup_*.json"))[-limit:]:
                backup = json.loads(backup_path.read_text())
                if backup.get("state") != "committed":
                    continue
                keys = {tuple(change["before"][key] for key in _KEY) for change in backup["changes"]}
                if backup.get("mode") == "repair":
                    applied.update(keys)
                elif backup.get("mode") == "rollback":
                    applied.difference_update(keys)
            planned = {tuple(operation["original"][key] for key in _KEY) for operation in operations}
            result["latest_plan"]["pending_rows"] = len(planned - applied)
            break
        except (OSError, ValueError, KeyError, TypeError):
            result["evidence_warning"] = "部分运行归档不可读取，保留未知状态"
    backups = sorted((path for directory in directories for path in directory.glob("backup_*.json")),
                     key=lambda path: path.name, reverse=True)[:limit]
    for path in backups:
        try:
            backup = json.loads(path.read_text())
            result["latest_backup"] = {"path": str(path), "state": backup.get("state"), "mode": backup.get("mode"),
                "committed": backup.get("state") == "committed", "committed_at": backup.get("committed_at"),
                "changed_rows": len(backup.get("changes", [])) if backup.get("state") == "committed" else 0}
            break
        except (OSError, ValueError, TypeError):
            result["evidence_warning"] = "部分运行归档不可读取，保留未知状态"
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--dry-run", action="store_true")
    action.add_argument("--status", action="store_true", help="只读查看配置与最近采集/提交摘要，不访问报价库")
    action.add_argument("--apply-plan", type=Path)
    action.add_argument("--rollback", type=Path)
    action.add_argument("--worker", help=argparse.SUPPRESS)
    parser.add_argument("--socket-timeout", type=float, default=7, help=argparse.SUPPRESS)
    parser.add_argument("--database", type=Path, help="只读采集目标库；审阅计划固定原库路径")
    parser.add_argument("--preview", action="store_true", help="apply/rollback仅核验CAS，不写库")
    args = parser.parse_args(argv)
    if args.worker:
        _worker(json.loads(args.worker), args.socket_timeout)
        return 0
    try:
        if args.status:
            result = status()
        elif args.dry_run:
            result = collect(database=args.database)
        else:
            result = apply_plan(args.apply_plan or args.rollback, apply=not args.preview, rollback=bool(args.rollback))
    except PipelineBusy as exc:
        print(json.dumps({"status": "busy", "reason": str(exc), "writes_database": False}, ensure_ascii=False))
        return 3
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 130 if result.get("status") == "interrupted" else 0


if __name__ == "__main__":
    raise SystemExit(main())
