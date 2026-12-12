# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Request-local artifact provenance shared by the read-only API services."""
import copy
from fnmatch import fnmatchcase
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

from data.artifacts import latest_artifact, read_json
from data.config import load_config

_READS = ContextVar("deck_artifact_reads", default=None)


def source_rule(cfg, selector):
    sources = cfg.get("sources") or {}
    if selector in sources:
        return sources[selector]
    return next((rule for pattern, rule in sources.items() if fnmatchcase(selector, pattern)), {})


def read_source(base, pattern, subdir="logs", *, fixed=None):
    cfg = load_config("artifact_readers")
    rule = source_rule(cfg, f"{subdir}/{pattern}")
    fixed = fixed or rule.get("fixed")
    path = latest_artifact(base / subdir, pattern, fixed)
    value = read_json(path, max_age_hours=rule.get("max_age_hours", cfg.get("max_age_hours")))
    key = f"{subdir}/{pattern}"
    value["meta"]["selector"] = key
    record_source(key, value["meta"])
    return path, value


def read_path(path, *, historical=False):
    """Track strict reads used by domain aggregators, including broken JSON."""
    cfg = load_config("artifact_readers")
    try:
        selector = str(Path(path).resolve().relative_to(Path(__file__).resolve().parents[2]))
    except ValueError:
        selector = str(path)
    rule = source_rule(cfg, selector)
    limit = None if historical else rule.get("max_age_hours", cfg.get("max_age_hours"))
    value = read_json(path, max_age_hours=limit)
    record_source(str(path), value["meta"])
    if not value["meta"]["available"]:
        raise ValueError(value["meta"]["error"])
    return value["data"]


def record_source(key, meta):
    active = _READS.get()
    if active is not None:
        active[key] = dict(meta)


def record_failure(source, error):
    record_source(source, {"available": False, "status": "unavailable", "stale": False,
                           "source": source, "data_date": None,
                           "error": f"{type(error).__name__}: {error}"})


def _cached_source(meta):
    """Recheck cache age and identity without claiming cached content was reread."""
    meta = dict(meta)
    if not meta.get("source") or not meta.get("source_version"):
        return meta
    try:
        stat = Path(meta["source"]).stat()
        if meta.get("source_version") != [stat.st_mtime_ns, stat.st_size]:
            meta.update(status="stale", stale=True, error="源文件已变化，缓存待刷新")
        stamp = datetime.fromisoformat(meta["generated_at"])
        meta["age_hours"] = max(0, (datetime.now(timezone.utc).timestamp() - stamp.timestamp()) / 3600)
        limit = meta.get("max_age_hours")
        if limit is not None and meta["age_hours"] > float(limit):
            meta.update(status="stale", stale=True, error=f"产物已超过 {limit} 小时有效期")
    except (OSError, ValueError, TypeError, KeyError) as exc:
        meta.update(status="unavailable", available=False, stale=True, error=str(exc))
    return meta


def observe(function):
    """Keep partial results useful while exposing failed sources to every caller."""
    @wraps(function)
    def wrapped(*args, **kwargs):
        parent = _READS.get()
        reads = {}
        token = _READS.set(reads)
        try:
            value = function(*args, **kwargs)
            if not isinstance(value, dict):
                return value
            original = value
            value = dict(value)
            saved = value.get("_meta") or {}
            sources = reads if reads else {key: _cached_source(meta) for key, meta in saved.get("sources", {}).items()}
            errors = [] if reads else list(saved.get("errors") or [])
            for name, item in value.items():
                if isinstance(item, dict) and item.get("ok") is False:
                    errors.append(f"{name}: {item.get('error') or item.get('reason') or '不可用'}")
            if value.get("error"):
                errors.append(str(value["error"]))
            unavailable = [key for key, item in sources.items() if item.get("available") is not True]
            stale = any(item.get("stale") for item in sources.values())
            errors += [f"{key}: {item.get('error')}" for key, item in sources.items() if item.get("error")]
            degraded = bool(unavailable or stale or errors or value.get("stale") or value.get("ok") is False)
            available = value.get("ok") is not False and (not sources or len(unavailable) < len(sources))
            meta = {"status": "available" if not degraded else ("partial" if available else "unavailable"),
                    "available": available, "stale": degraded,
                    "sources": sources, "errors": list(dict.fromkeys(errors)),
                    "checked_at": datetime.now(timezone.utc).isoformat()}
            value.update(_meta=meta, stale=meta["stale"], status=meta["status"])
            # The domain may return its own cached dictionary on the next call.
            # Preserve its evidence too; a cache hit is not a new successful read.
            original["_meta"] = meta
            if parent is not None:
                parent.update(sources)
            return value
        finally:
            _READS.reset(token)
    return wrapped


def payload(value):
    """Consumers may enrich rows without changing the shared cached snapshot."""
    return copy.deepcopy(value["data"])
