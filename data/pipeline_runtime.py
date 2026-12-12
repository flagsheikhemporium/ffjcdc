"""Shared pipeline results, process locks and read-only data freshness checks."""
import json
import os
import sqlite3
import tempfile
import threading
import time
import uuid
from bisect import bisect_right
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from data.config import BASE, load_params

_FRESHNESS_CACHE = {}
_FRESHNESS_LOCK = threading.Lock()
_CALENDAR_CACHE = {}
_CALENDAR_LOCK = threading.Lock()


class StepResult(dict):
    """JSON-compatible result; truthiness preserves the old run_step bool contract."""

    def __bool__(self):
        return self.get("status") == "success"


def step_result(name, status, reason="", **details):
    return StepResult(name=name, status=status, ok=status == "success", reason=reason, **details)


def normalize_result(name, value):
    if isinstance(value, dict) and value.get("status") in {"success", "failed", "skipped"}:
        return StepResult({**value, "name": name})
    # A missing return value is not evidence of success.
    return step_result(name, "success" if value is True else "failed",
                       "" if value is True else "步骤未返回成功结果")


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".pending-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            # CPython's JSON encoder treats a dict subclass with false bool as
            # empty. Failed/skipped StepResult objects still contain evidence.
            def plain(item):
                if isinstance(item, dict):
                    return {key: plain(val) for key, val in item.items()}
                if isinstance(item, (list, tuple)):
                    return [plain(val) for val in item]
                return item
            json.dump(plain(value), handle, ensure_ascii=False, indent=1, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


class PipelineBusy(RuntimeError):
    pass


@contextmanager
def process_lock(path):
    """OS-owned guard plus a transient marker consumed by existing schedulers.

    The guard stays at a stable inode. Kernel locks release on crashes; an active
    owner never expires merely because a long update exceeded a timeout.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    guard = open(path.with_name(path.name + ".guard"), "a+b")
    locked = False
    token = uuid.uuid4().hex
    try:
        if os.name == "nt":
            import msvcrt
            guard.seek(0, os.SEEK_END)
            if not guard.tell():
                guard.write(b"\0")
                guard.flush()
            guard.seek(0)
            try:
                msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise PipelineBusy("另一任务持有运行锁") from exc
        else:
            import fcntl
            try:
                fcntl.flock(guard.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise PipelineBusy("另一任务持有运行锁") from exc
        locked = True
        atomic_json(path, {"pid": os.getpid(), "token": token, "started_at": time.time()})
        yield
    finally:
        try:
            if locked:
                try:
                    if json.loads(path.read_text(encoding="utf-8")).get("token") == token:
                        path.unlink(missing_ok=True)
                except (FileNotFoundError, ValueError):
                    pass
                finally:
                    if os.name == "nt":
                        guard.seek(0)
                        msvcrt.locking(guard.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(guard.fileno(), fcntl.LOCK_UN)
        finally:
            guard.close()


def _calendar_version(stat):
    # ctime/inode also invalidate a same-size rewrite preserving mtime, or an
    # atomic file replacement. No time-based TTL can hide a completed edit.
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def _calendar_sessions(path):
    """Cache only parsed, immutable calendar data; reread on file changes.

    Parsing keeps the original row/date/open validation. An invalid or missing
    calendar never reuses a formerly valid value. Holding the lock also avoids
    duplicate parsing when several HTTP requests arrive at once.
    """
    key = str(path.resolve())
    with _CALENDAR_LOCK:
        version = _calendar_version(path.stat())
        cached = _CALENDAR_CACHE.get(key)
        if cached is not None and cached[0] == version:
            return cached[1]
        with path.open(encoding="utf-8") as handle:
            before = _calendar_version(os.fstat(handle.fileno()))
            calendar = json.load(handle)
            after = _calendar_version(os.fstat(handle.fileno()))
        rows = calendar.get("sessions", calendar.get("dates", [])) if isinstance(calendar, dict) else calendar
        dates, sessions = [], []
        for row in rows:
            raw = row.get("date", row.get("cal_date")) if isinstance(row, dict) else row
            date = datetime.strptime(str(raw).replace("-", ""), "%Y%m%d").date()
            dates.append(date)
            if not isinstance(row, dict) or str(row.get("is_open", 1)).lower() in {"1", "true"}:
                sessions.append(date)
        parsed = (min(dates) if dates else None, max(dates) if dates else None,
                  tuple(sorted(sessions)))
        # A concurrently rewritten/replaced file is usable for this read, as
        # before, but must not become a cached answer for subsequent reads.
        if before == after == _calendar_version(path.stat()):
            if len(_CALENDAR_CACHE) >= 16 and key not in _CALENDAR_CACHE:
                _CALENDAR_CACHE.clear()
            _CALENDAR_CACHE[key] = (after, parsed)
        return parsed


def _expected_date(now, config):
    cutoff = now.date() - timedelta(days=now.hour < int(config.get("daily_close_hour", 15) or 15))
    calendar_path = config.get("trade_calendar_file")
    if calendar_path:
        path = Path(calendar_path)
        if not path.is_absolute():
            path = BASE / path
        try:
            first, last, sessions = _calendar_sessions(path)
            position = bisect_right(sessions, cutoff)
            if first is not None and first <= cutoff <= last and position:
                return sessions[position - 1].isoformat(), "local_calendar"
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    while cutoff.weekday() >= 5:
        cutoff -= timedelta(days=1)
    return cutoff.isoformat(), "weekday_fallback"


def data_freshness(db_path, now=None):
    """Inspect real qfq bar dates and coverage without creating or mutating a DB.

    In the absence of a local exchange calendar the weekday fallback is
    deliberately conservative on holidays, and its source is exposed to users.
    """
    now = now or datetime.now(ZoneInfo("Asia/Shanghai"))
    if now.tzinfo is not None:
        now = now.astimezone(ZoneInfo("Asia/Shanghai"))
    config = load_params().get("data", {}) or {}
    config_error = None
    try:
        minimum = int(config.get("minimum_daily_coverage", 4000) or 4000)
        close_hour = int(config.get("daily_close_hour", 15) or 15)
        if minimum < 1 or not 0 <= close_hour <= 23:
            raise ValueError("coverage must be positive and close hour must be 0..23")
        expected, source = _expected_date(now, config)
    except (ValueError, TypeError) as exc:
        minimum = 4000
        expected, source = _expected_date(now, {})
        config_error = f"行情新鲜度配置无效: {exc}"
    result = {"ok": False, "data_date": None, "latest_date": None,
              "expected_date": expected, "coverage_count": 0,
              "minimum_coverage": minimum, "calendar_source": source, "partial_current_day": False}
    if config_error:
        return {**result, "reason": config_error}
    path = Path(db_path)
    if not path.is_file():
        return {**result, "reason": "行情数据库缺失"}
    try:
        ttl = max(0, float(config.get("freshness_cache_seconds", 15)))
        def version(file):
            stat = file.stat() if file.exists() else None
            return (stat.st_mtime_ns, stat.st_size) if stat else None
        key = (str(path.resolve()), version(path), version(Path(str(path) + "-wal")),
               expected, now.date().isoformat(), source, minimum)
        with _FRESHNESS_LOCK:
            hit = _FRESHNESS_CACHE.get(key)
            if hit and time.monotonic() - hit[0] < ttl:
                return dict(hit[1])
    except (OSError, TypeError, ValueError):
        key, ttl = None, 0
    try:
        with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3) as con:
            con.execute("PRAGMA query_only=ON")
            # One read snapshot; the covering index supports two bounded seeks
            # rather than evaluating a conditional MAX across the full history.
            con.execute('BEGIN')
            row = con.execute("SELECT date FROM daily_bar WHERE adjust='qfq' "
                              "ORDER BY date DESC LIMIT 1").fetchone()
            latest = row[0] if row else None
            row = con.execute("SELECT date FROM daily_bar WHERE adjust='qfq' AND date<=? "
                              "ORDER BY date DESC LIMIT 1", (expected,)).fetchone()
            available = row[0] if row else None
            result.update(data_date=available, latest_date=latest,
                          partial_current_day=bool(latest and expected < latest <= now.date().isoformat()))
            target = expected if available == expected else available
            if target:
                result["coverage_count"] = con.execute(
                    "SELECT COUNT(DISTINCT code) FROM daily_bar WHERE date=? AND adjust='qfq' "
                    "AND code NOT LIKE 'sh.%' AND code NOT LIKE 'sz.%'", (target,)).fetchone()[0]
            future = bool(latest and latest > now.date().isoformat())
            result["ok"] = bool(not future and available == expected and result["coverage_count"] >= minimum)
            result["reason"] = ("行情日期与覆盖率通过" if result["ok"] else
                                (f"行情包含未来日期 {latest}" if future else
                                 f"行情未就绪：最新 {available or '无'}，应到 {expected}，覆盖 {result['coverage_count']}/{minimum}"))
    except sqlite3.Error as exc:
        result["reason"] = f"行情数据库不可读: {exc}"
    if key is not None and ttl:
        with _FRESHNESS_LOCK:
            if len(_FRESHNESS_CACHE) >= 16:
                _FRESHNESS_CACHE.clear()
            _FRESHNESS_CACHE[key] = (time.monotonic(), dict(result))
    return result


def pipeline_summary(steps, freshness):
    failed = [step["name"] for step in steps if step["status"] == "failed"]
    skipped = [step["name"] for step in steps if step["status"] == "skipped"]
    return {"status": "done" if not failed and not skipped and freshness.get("ok") else "done_with_issues",
            "steps": steps, "failed_steps": failed, "skipped_steps": skipped,
            "freshness": freshness, "data_date": freshness.get("data_date"),
            "summary": [f"{step['name']}: {step['status']}" + (f" · {step['reason']}" if step.get("reason") else "") for step in steps]}
