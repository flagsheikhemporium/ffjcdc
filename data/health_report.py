"""Read persisted health scans without treating an old result as a live check."""
import json
import math
from datetime import datetime
from pathlib import Path

from data.config import load_config

BASE = Path(__file__).resolve().parent.parent


def _timestamp(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("扫描时间格式无效")
    return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))


def health_summary(base=None, *, now=None):
    """Return brief ``level/msg`` and alert ``alerts`` from the latest scan.

    Report timestamps select the newest scan and determine freshness. Only a
    report without ``ts`` uses its file modification time. An unreadable report
    remains an explicit warning rather than becoming a successful scan.
    """
    root = Path(base) if base is not None else BASE
    current = now if now is not None else datetime.now()
    result = {"status": "missing", "level": "mid", "msg": "健康扫描报告缺失，尚无可用检查结果",
              "ts": None, "age_hours": None, "stale": None, "all_ok": None,
              "bad": [], "report": None, "alerts": []}
    candidates = []
    errors = []
    for path in (root / "report").glob("health_scan_*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("all_ok"), bool):
                raise ValueError("扫描结果结构无效")
            stamp = (_timestamp(data["ts"]) if data.get("ts") is not None
                     else datetime.fromtimestamp(path.stat().st_mtime))
            bad = data.get("bad", [])
            if not isinstance(bad, list) or any(not isinstance(item, str) for item in bad):
                raise ValueError("失败明细结构无效")
            candidates.append((stamp.timestamp(), path.name, path, stamp, data, bad))
        except (OSError, ValueError, TypeError) as exc:
            errors.append(f"{path.name}: {exc}")

    if not candidates:
        if errors:
            result.update(status="invalid", msg="健康扫描报告损坏，无法确认系统健康", errors=errors)
        result["alerts"] = [{"level": result["level"], "cat": "系统", "msg": result["msg"]}]
        return result

    _, _, path, stamp, data, bad = max(candidates, key=lambda item: item[:2])
    age = max(0.0, (current.timestamp() - stamp.timestamp()) / 3600)
    cfg = load_config("health_scan", config_dir=root / "config")
    configured = cfg.get("freshness", {})
    max_age = configured.get("max_age_hours") if isinstance(configured, dict) else None
    valid_limit = (isinstance(max_age, (int, float)) and not isinstance(max_age, bool)
                   and math.isfinite(max_age) and max_age > 0)
    stale = age > max_age if valid_limit else None
    ts = stamp.isoformat(sep=" ", timespec="seconds")
    result.update(ts=ts, age_hours=round(age, 1), stale=stale, all_ok=data["all_ok"],
                  bad=bad, report=str(path.relative_to(root)))
    details = "；".join(bad) or "未提供失败明细"
    if stale:
        msg = f"健康扫描已过期（{ts}，{age:.1f}h 前）"
        if not data["all_ok"]:
            msg += f"；历史扫描失败：{details}"
        result.update(status="stale", level="mid", msg=msg)
    elif not data["all_ok"]:
        result.update(status="failed", level="high", msg=f"健康扫描失败（{ts}）：{details}")
    elif valid_limit:
        pages, apis = data.get("pages", {}), data.get("apis", {})
        pages = pages if isinstance(pages, dict) else {}
        apis = apis if isinstance(apis, dict) else {}
        result.update(status="ok", level="ok", msg=(
            f"全站健康（{ts}；{pages.get('ok', '?')}/{pages.get('n', '?')} 页 · "
            f"{apis.get('ok', '?')}/{apis.get('n', '?')} API · "
            f"一致性{'✅' if data.get('consistency') else '❌'}）"))
    else:
        result.update(status="invalid", level="mid", msg=f"健康扫描新鲜度阈值未配置或无效（扫描 {ts}）")

    if not valid_limit:
        result["msg"] += "；无法确认报告是否过期" if not data["all_ok"] else ""
    if errors:
        result["errors"] = errors
    if result["level"] != "ok":
        result["alerts"].append({"level": result["level"], "cat": "系统", "msg": result["msg"]})
    if errors:
        result["alerts"].append({"level": "mid", "cat": "系统", "msg": "部分健康扫描报告损坏，已使用可读取的扫描结果"})
    return result
