# free signals: https://194-242-56-10.sslip.io/m/gh
"""Shared artifact selection and explicit availability; readers never write data."""
import json
import math
from datetime import date, datetime, timezone
from pathlib import Path


def latest_artifact(folder, pattern, fixed=None):
    folder = Path(folder)
    files = [path for path in folder.glob(pattern) if path.is_file()
             and not any(part in path.stem for part in ("_test", "_old", "_done", "_calib"))]
    if fixed and (folder / fixed).is_file():
        files.append(folder / fixed)
    return max(files, key=lambda path: (path.stat().st_mtime_ns, path.name)) if files else None


def _document(path, unknown_values=None):
    if path is None:
        raise ValueError("产物缺失")
    def invalid_constant(value):
        if unknown_values is not None:
            unknown_values.append(value)
            return None
        raise ValueError(f"非法 JSON 数值: {value}")
    def number(value):
        parsed = float(value)
        return parsed if math.isfinite(parsed) else invalid_constant(value)
    return json.loads(Path(path).read_text(encoding="utf-8"), parse_constant=invalid_constant, parse_float=number)


def read_artifact(path):
    """Strict decision/evidence reader: missing/corrupt evidence must raise."""
    return _document(path)


def _day(value):
    try:
        return date.fromisoformat(str(value)[:10]).isoformat()
    except (ValueError, TypeError):
        return None


def read_json(path, *, expected_date=None, max_age_hours=None, now=None):
    """Separate content date from generation time and surface every read failure.

    File mtime is only an age fallback, never a substitute for a content date.
    A valid empty object/array remains available. Invalid data is never replaced
    with a previous successful snapshot by this reader.
    """
    meta = {"available": False, "status": "missing", "stale": False,
            "source": str(path) if path is not None else None, "data_date": None,
            "generated_at": None, "age_hours": None, "error": None}
    try:
        expected = _day(expected_date) if expected_date is not None else None
        if expected_date is not None and expected is None:
            raise ValueError("应有交易日无效")
        if max_age_hours is not None and (not math.isfinite(float(max_age_hours)) or float(max_age_hours) < 0):
            raise ValueError("产物有效期必须为有限非负小时数")
        unknown_values = []
        value = _document(path, unknown_values)
        if not isinstance(value, (dict, list)):
            raise ValueError("产物根节点必须为对象或数组")
        stat = Path(path).stat()
        current = now or datetime.now(timezone.utc)
        generated = None
        if isinstance(value, dict):
            meta["data_date"] = next((_day(value.get(key)) for key in
                                      ("data_date", "date", "pool_date", "asof") if _day(value.get(key))), None)
            generated = value.get("generated_at") or value.get("updated_at") or value.get("ts")
        try:
            stamp = datetime.fromisoformat(str(generated).replace("Z", "+00:00")) if generated else None
            if stamp is not None and stamp.tzinfo is None:
                stamp = stamp.astimezone()
        except (ValueError, TypeError):
            stamp = None
        stamp = stamp or datetime.fromtimestamp(stat.st_mtime, timezone.utc)
        meta.update(available=True, status="available", generated_at=stamp.isoformat(),
                    age_hours=round(max(0.0, (current.timestamp() - stamp.timestamp()) / 3600), 3),
                    source_version=[stat.st_mtime_ns, stat.st_size], max_age_hours=max_age_hours)
        problems = []
        if unknown_values:
            meta["unknown_numeric_values"] = len(unknown_values)
            problems.append(f"{len(unknown_values)} 个非有限数值已标注为未知")
        if expected_date is not None and meta["data_date"] != expected:
            problems.append(f"数据日 {meta['data_date'] or '未知'} 与应有交易日 {expected_date} 不一致")
        if max_age_hours is not None and meta["age_hours"] > float(max_age_hours):
            problems.append(f"产物已超过 {max_age_hours} 小时有效期")
        if problems:
            meta.update(status="partial" if unknown_values else "stale", stale=True, error="；".join(problems))
        return {"data": value, "meta": meta}
    except (OSError, ValueError, TypeError) as exc:
        meta.update(status="missing" if path is None or isinstance(exc, FileNotFoundError) else "invalid",
                    error=f"{type(exc).__name__}: {exc}")
        return {"data": {}, "meta": meta}
