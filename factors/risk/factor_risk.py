# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""Read-only factor evidence aggregation; missing/stale evidence disables express.

All thresholds, families and historical parameter provenance live in factor_risk
YAML. Health selection uses canonical data-date filenames and mtime, never seeds
or row-count preference for old files. Build writes derived JSON only.
"""
import csv
import hashlib
import io
import json
import math
import re
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent.parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
from data.config import load_config, resolve_cache_dir
from data.pipeline_runtime import atomic_json, data_freshness
from strategy.decision_cards import latest_artifact, read_artifact


def _config():
    cfg = load_config("factor_risk", strict=True)
    for key in ("minimum_icir", "minimum_t", "minimum_win_rate", "maximum_crowding", "minimum_n_days"):
        value = float(cfg["thresholds"][key])
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"Invalid factor_risk.thresholds.{key}")
    lag = cfg["evidence"]["maximum_lag_days"]
    if isinstance(lag, bool) or int(lag) != float(lag) or int(lag) < 0:
        raise ValueError("Invalid maximum_lag_days")
    if not 0 < float(cfg["evidence"]["minimum_registry_coverage"]) <= 1:
        raise ValueError("Invalid minimum_registry_coverage")
    return cfg


def _path(value):
    path = Path(value)
    return path if path.is_absolute() else BASE / path


def _date(value):
    raw = str(value or "")[:10]
    for pattern in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(raw, pattern).date()
        except ValueError:
            pass
    return None


def _num(row, key, default=None):
    try:
        value = float(row.get(key))
        return value if math.isfinite(value) else default
    except (TypeError, ValueError):
        return default


def _family_of(name, cfg=None):
    cfg = cfg or _config()
    for family, members in cfg["families"].items():
        if name in members:
            return family
    for rule in cfg["family_prefixes"]:
        if name.startswith(tuple(rule["prefixes"])):
            return rule["family"]
    return name.split("_")[0][:int(cfg["family_fallback_prefix_length"])]


def load_health_snapshot(cfg=None):
    cfg = cfg or _config()
    folder = _path(cfg["health_directory"])
    candidates = []
    for path in folder.glob("health_*.csv"):
        match = re.fullmatch(r"health_(\d{8}|\d{4}-\d{2}-\d{2})\.csv", path.name)
        if match and _date(match.group(1)):
            candidates.append((_date(match.group(1)), path.stat().st_mtime_ns, path.name, path))
    if not candidates:
        return {"source": None, "file_date": None, "rows": [], "error": "canonical health缺失；seed不是有效新证据"}
    day, _, _, path = max(candidates)
    try:
        raw = path.read_bytes()
        rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))
        if not rows or any(not row.get("factor") for row in rows):
            raise ValueError("health rows为空或factor列缺失")
        return {"source": str(path), "file_date": day.isoformat(), "rows": rows, "error": None,
                "source_sha256": hashlib.sha256(raw).hexdigest()}
    except (OSError, ValueError, csv.Error) as exc:
        # A corrupt latest file is an error, never permission to reuse stale data.
        return {"source": str(path), "file_date": day.isoformat(), "rows": [], "error": str(exc)}


def load_health():
    try:
        return load_health_snapshot()["rows"]
    except (ValueError, KeyError):
        return []


def _freshness(now=None):
    return data_freshness(resolve_cache_dir() / "bars.db", now=now)


def _registry_names():
    uri = (resolve_cache_dir() / "factor_pool.db").resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=3)
    try:
        return {name for name, in con.execute("SELECT name FROM factors")}
    finally:
        con.close()


def _row_evidence(row, cfg, cutoff):
    """Only contemporaneous parameters may fill missing metrics, never old F1 seeds."""
    metrics = {key: _num(row, key) for key in ("icir120", "t120", "ic_win_rate", "crowding", "n_days")}
    reasons = []
    day = _date(row.get("last_date"))
    if cfg["evidence"]["require_data_date"] and (day is None or cutoff is None or day < cutoff):
        reasons.append("指标数据日期缺失或过期")
    historical = cfg.get("historical_parameters") or {}
    historical_day = _date(historical.get("as_of"))
    supplemental = (historical.get("table") or {}).get(row["factor"], {})
    if supplemental and cutoff and historical_day and historical_day >= cutoff:
        for key, source in (("ic_win_rate", "win_rate"), ("crowding", "crowd_proxy"), ("n_days", "n_days")):
            if metrics[key] is None:
                metrics[key] = _num(supplemental, source)
    if any(value is None for value in metrics.values()):
        reasons.append("原强因子门槛所需指标不全")
    return metrics, reasons


def build(now=None):
    cfg = _config()
    now = now or datetime.now()
    snapshot = load_health_snapshot(cfg)
    fresh = _freshness(now)
    expected = _date(fresh.get("expected_date"))
    cutoff = expected - timedelta(days=int(cfg["evidence"]["maximum_lag_days"])) if expected else None
    rows = snapshot["rows"]
    global_reasons = []
    if snapshot["error"]:
        global_reasons.append(snapshot["error"])
    if not cutoff or not _date(snapshot["file_date"]) or _date(snapshot["file_date"]) < cutoff:
        global_reasons.append("health文件日期缺失或过期")
    if cfg["evidence"]["require_complete_market_data"] and not fresh.get("ok"):
        global_reasons.append("行情日期或覆盖率未通过")
    registry_coverage = None
    try:
        registered = _registry_names()
        if not registered:
            raise ValueError("注册表为空")
        registry_coverage = len(registered & {row["factor"] for row in rows}) / len(registered)
        if registry_coverage < float(cfg["evidence"]["minimum_registry_coverage"]):
            global_reasons.append("当前health未覆盖配置要求的注册表比例；不能回退旧全量seed")
    except (OSError, ValueError, sqlite3.Error) as exc:
        global_reasons.append(f"无法核对真实注册表覆盖：{exc}")
    manifest_path = latest_artifact(_path(cfg["manifest_directory"]), "factor_manifest_*.json")
    try:
        manifest = read_artifact(manifest_path)
        excluded = {r.get("code") or r.get("name") for r in manifest.get("factors", [])
                    if r.get("category") in cfg["excluded_categories"]}
    except (ValueError, OSError, TypeError) as exc:
        excluded = set()
        global_reasons.append(f"manifest不可读，不能核对低频排除：{exc}")
    families = {}
    for row in rows:
        family = _family_of(row["factor"], cfg)
        families.setdefault(family, []).append(row["factor"])
    candidates, archive = [], []
    thresholds = cfg["thresholds"]
    complete = 0
    for row in rows:
        name = row["factor"]
        family = _family_of(name, cfg)
        metrics, reasons = _row_evidence(row, cfg, cutoff)
        if not reasons:
            complete += 1
        status = row.get("status", "")
        eligible_status = status in cfg["eligible_statuses"] or any(token in status for token in cfg["eligible_status_contains"])
        exposed = cfg["style_exposed"].get(name)
        historical = (cfg.get("historical_parameters", {}).get("table") or {}).get(name, {})
        historical_exposed = str(historical.get("style_exposed", "")).lower() == "true"
        eligible = not global_reasons and not reasons and eligible_status and name not in excluded and name not in cfg["express_banned"] and not exposed and not historical_exposed
        if eligible:
            eligible = (metrics["icir120"] >= float(thresholds["minimum_icir"])
                        and metrics["t120"] >= float(thresholds["minimum_t"])
                        and metrics["ic_win_rate"] >= float(thresholds["minimum_win_rate"])
                        and metrics["crowding"] < float(thresholds["maximum_crowding"])
                        and metrics["n_days"] >= float(thresholds["minimum_n_days"]))
        if eligible:
            candidates.append({"factor": name, "family": family, "status": status,
                               **metrics, "icir120": round(metrics["icir120"], 3), "last_date": row.get("last_date")})
        archive.append({"factor": name, "family": family, "status": status, **metrics,
                        "half_life": _num(row, "half_life_months"), "last_date": row.get("last_date", ""),
                        "evidence_status": "insufficient" if reasons or global_reasons else "ok",
                        "evidence_reasons": global_reasons + reasons,
                        "style_exposed": bool(exposed or historical_exposed),
                        "style_exposed_note": (exposed or {}).get("note", ""),
                        "neutral_icir": (exposed or {}).get("neutral_icir"),
                        "family_size": len(families[family]),
                        "family_members": families[family][:int(cfg["archive_family_members_limit"])]})
    best = {}
    for candidate in candidates:
        prior = best.get(candidate["family"])
        if prior is None or candidate["icir120"] > prior["icir120"]:
            best[candidate["family"]] = candidate
    strong = sorted(best.values(), key=lambda row: -row["icir120"])
    strong_names = {row["factor"] for row in strong}
    for row in archive:
        row["is_strong"] = row["is_family_rep"] = row["factor"] in strong_names
    monitor = cfg["low_turnover_monitor"]
    monitor_row = next((row for row in rows if row["factor"] == monitor["factor"]), None)
    low_turnover = None
    if monitor_row:
        icir, recent = _num(monitor_row, "icir120"), _num(monitor_row, "ic60_short")
        alert = ((icir is not None and icir < float(monitor["minimum_icir"]))
                 or (recent is not None and recent < float(monitor["minimum_recent_ic"])))
        low_turnover = {"factor": monitor["factor"], "status": monitor_row.get("status"), "icir120": icir,
                        "ic60_short": recent, "t120": _num(monitor_row, "t120"), "alert": alert,
                        "replace_with": monitor["replacement_note"] if alert else ""}
    if not complete:
        global_reasons.append("没有指标完整且数据日期有效的因子；历史seed不能充当当前健康证据")
    result = {"ts": now.strftime("%Y-%m-%d %H:%M:%S"), "source_health": snapshot["source"],
              "source_health_sha256": snapshot.get("source_sha256"), "registry_coverage": registry_coverage,
              "health_file_date": snapshot["file_date"], "expected_date": fresh.get("expected_date"),
              "data_date": max((row.get("last_date") or "" for row in rows), default="") or None,
              "evidence_status": "insufficient" if global_reasons else "ok", "evidence_reasons": global_reasons,
              "n_factors": len(rows), "n_evidence_complete": complete,
              "n_strong_nominal": len(candidates), "n_strong_independent": len(strong),
              "family_count": len(families), "families": {name: len(items) for name, items in families.items()},
              "strong": strong, "archive": archive, "low_turnover_monitor": low_turnover,
              "thresholds": thresholds, "market_freshness": fresh,
              "note": "仅带当前完整证据的因子可经原门槛与家族去重进入直通；零强alpha不构成执行错误。"}
    path = _path(cfg["output_directory"]) / f"factor_risk_{now:%Y%m%d_%H%M%S_%f}.json"
    atomic_json(path, result)
    print(f"factor_risk: {path.name} | {len(rows)} 因子；证据 {result['evidence_status']}；独立强因子 {len(strong)}")
    return path


def latest():
    """Never return historical/stale express permissions as current eligibility."""
    try:
        cfg = _config()
        path = latest_artifact(_path(cfg["output_directory"]), "factor_risk_*.json")
        if path is None:
            return {}
        result = read_artifact(path)
        fresh = _freshness()
        expected = _date(fresh.get("expected_date"))
        day = _date(result.get("data_date"))
        lag = int(cfg["evidence"]["maximum_lag_days"])
        blocked = result.get("evidence_status") != "ok" or expected is None or day is None or day < expected - timedelta(days=lag)
        snapshot = load_health_snapshot(cfg)
        if (snapshot.get("error") or not result.get("source_health") or
                _path(result["source_health"]).resolve() != _path(snapshot["source"]).resolve() or
                result.get("source_health_sha256") != snapshot.get("source_sha256")):
            blocked = True
        if cfg["evidence"]["require_complete_market_data"] and not fresh.get("ok"):
            blocked = True
        if blocked:
            result = {**result, "strong": [], "n_strong_nominal": 0, "n_strong_independent": 0,
                      "evidence_status": "insufficient", "express_blocked": True}
        return result
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return {"strong": [], "n_strong_independent": 0, "evidence_status": "insufficient",
                "express_blocked": True, "error": str(exc)}


if __name__ == "__main__":
    try:
        artifact = build()
        payload = read_artifact(artifact)
        raise SystemExit(0 if payload["evidence_status"] == "ok" else 1)
    except (OSError, ValueError, KeyError) as exc:
        print(json.dumps({"evidence_status": "insufficient", "error": str(exc)}, ensure_ascii=False))
        raise SystemExit(1)
