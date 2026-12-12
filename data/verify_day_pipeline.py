# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""只读验证每日管道的全部环节；JSON保留每项证据及真实失败。

配置来源：pipeline_verification.yaml(.example)。行情新鲜度使用共享只读
pipeline_runtime.data_freshness；验证器不创建DailyCache、不重建因子或修改持仓。
"""
import json
import math
import sqlite3
import subprocess
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

import pandas as pd

BASE = Path(__file__).resolve().parent.parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from data.config import load_config, resolve_cache_dir
from data.pipeline_runtime import atomic_json, data_freshness
from strategy.decision_cards import latest_artifact, read_artifact


def _result(status, reason, **evidence):
    return {"status": status, "reason": reason, "evidence": evidence}


def _path(value):
    path = Path(value)
    return path if path.is_absolute() else BASE / path


def _api(path, cfg):
    api = cfg["api"]
    url = str(api["base_url"]).rstrip("/") + path
    with urllib.request.urlopen(url, timeout=float(api["timeout_seconds"])) as response:
        payload = json.load(response)
    if not isinstance(payload, dict):
        raise ValueError(f"{url} 返回结构无效")
    return payload


def _registry():
    uri = (resolve_cache_dir() / "factor_pool.db").resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=3)
    try:
        return {name: {"status": status, "score": score} for name, status, score in
                con.execute("SELECT name,status,score FROM factors")}
    finally:
        con.close()


def _daily(cfg):
    folder = _path(cfg["artifacts"]["daily_directory"])
    path = latest_artifact(folder, "daily_*.csv")
    if path is None:
        raise ValueError(f"daily CSV缺失：{folder}")
    frame = pd.read_csv(path)
    meta_path = path.with_suffix(".meta.json")
    meta = read_artifact(meta_path) if meta_path.exists() else {}
    return path, frame, meta


def _panel_check(cfg, expected_date=None):
    path, frame, meta = _daily(cfg)
    registry = _registry()
    rules = cfg["daily_panel"]
    threshold = float(rules["minimum_nonnull_fraction"])
    minimum = int(rules["minimum_available_columns"])
    names = rules["required_factors"]
    if not names or not 0 <= threshold <= 1 or not 1 <= minimum <= len(names):
        raise ValueError("daily_panel完整率/列门槛配置无效")
    columns = {}
    for name in names:
        column = f"{name}_rank"
        values = pd.to_numeric(frame[column], errors="coerce") if column in frame else pd.Series(dtype=float)
        valid = values.map(lambda value: pd.notna(value) and math.isfinite(value))
        fraction = float(valid.mean()) if len(valid) else 0.0
        columns[column] = {"nonnull_fraction": fraction, "available": fraction >= threshold,
                           "registry": registry.get(name), "registered": name in registry}
    available = sum(item["available"] and item["registered"] for item in columns.values())
    days = pd.to_datetime(frame["date"], errors="coerce") if "date" in frame else pd.Series(dtype="datetime64[ns]")
    dates = sorted(set(days.dropna().dt.strftime("%Y-%m-%d")))
    current = bool(expected_date and len(days) == len(frame) and len(days) > 0
                   and days.notna().all() and dates == [str(expected_date)[:10]])
    reason = f"已登记rank列可用 {available}/{len(names)}，至少需{minimum}"
    if not current:
        reason += f"；面板日期 {dates or '未知'} 与应有交易日 {expected_date or '未知'} 不一致"
    return _result("PASS" if available >= minimum and current else "FAIL", reason,
                   source=str(path), source_kind=meta.get("source", "unknown"), columns=columns,
                   panel_dates=dates, expected_date=expected_date)


def _artifact_check(pattern, fixed, key, expected_date):
    path = latest_artifact(BASE / "logs", pattern, fixed)
    payload = read_artifact(path)
    if not isinstance(payload, dict) or not isinstance(payload.get(key), list):
        raise ValueError(f"{path} 结构无效：{key}必须为数组")
    actual = str(payload.get("date") or payload.get("pool_date") or "")[:10]
    ok = bool(actual and expected_date and actual == expected_date)
    return _result("PASS" if ok else "FAIL", f"{key}={len(payload[key])}，内容日期{actual or '未知'}",
                   source=str(path), data_date=actual, expected_date=expected_date, count=len(payload[key]))


def _strong_check(cfg, expected_date):
    folder = _path(cfg["artifacts"]["factor_risk_directory"])
    path = latest_artifact(folder, "factor_risk_*.json")
    payload = read_artifact(path)
    health = latest_artifact(_path(cfg["artifacts"]["health_directory"]), "health_[0-9]*.csv")
    source = payload.get("source_health")
    archive = payload.get("archive") or []
    dated = [r for r in archive if isinstance(r, dict) and str(r.get("last_date") or "")[:10] == expected_date]
    generated = str(payload.get("ts") or "")[:10]
    problems = []
    if payload.get("evidence_status") != "ok":
        problems.append("强因子产物自检未通过或缺少证据状态")
    if not expected_date or not generated or generated < expected_date:
        problems.append("强因子产物过期或无日期")
    if cfg["factor_evidence"]["require_current_health_source"] and (
            not source or health is None or _path(source).resolve() != health.resolve()):
        problems.append("强因子产物未引用当前health证据")
    if cfg["factor_evidence"]["require_evidence_dates"] and not dated:
        problems.append("没有带有效数据日期的因子证据，不能用文件生成时间替代")
    n_ind = int(payload.get("n_strong_independent", 0))
    return _result("FAIL" if problems else ("WARN" if n_ind == 0 else "PASS"),
                   "；".join(problems) if problems else ("当前无强alpha，直通保持禁用" if n_ind == 0 else f"独立强因子{n_ind}"),
                   source=str(path), generated_date=generated, source_health=source,
                   latest_health=str(health) if health else None, dated_factors=len(dated),
                   n_strong_independent=n_ind, n_strong_nominal=payload.get("n_strong_nominal"))


def _consistency(cfg):
    rule = cfg["consistency"]
    result = subprocess.run([sys.executable, "-B", str(_path(rule["script"])), "--json"], cwd=str(BASE),
                            capture_output=True, text=True, encoding="utf-8", errors="replace",
                            timeout=float(rule["timeout_seconds"]))
    report = None
    for line in reversed((result.stdout or "").splitlines()):
        try:
            candidate = json.loads(line)
        except ValueError:
            continue
        if isinstance(candidate, dict) and isinstance(candidate.get("checks"), list):
            report = candidate
            break
    success = result.returncode == 0 and report is not None and report.get("status") == "success"
    evidence = {"returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr}
    if report is not None:
        evidence["report"] = report
    return _result("PASS" if success else "FAIL", f"一致性检查退出码{result.returncode}" + (
        "；未收到结构化完整结果" if report is None else ""), **evidence)


def _live_validation(cfg):
    payload = _api(cfg["api"]["validation_path"], cfg)
    rule = cfg["live_validation"]
    diagnosis = payload.get("diagnosis") or {}
    down = diagnosis.get("down_warn") or []
    sampled = [r for r in diagnosis.get("by_type", []) if int(r.get("n", 0)) >= int(rule["minimum_samples_per_type"])]
    ok = bool(payload.get("ok")) and len(sampled) >= int(rule["minimum_sampled_types"]) and len(down) <= int(rule["maximum_down_warnings"])
    return _result("PASS" if ok else "FAIL", f"有样本类型{len(sampled)}，降权提示{len(down)}", response=payload)


def _chain(cfg):
    payload = _api(cfg["api"]["chain_path"], cfg)
    chain = payload.get("chain") or []
    names = [node.get("name") for node in chain]
    bad = [node for node in chain if node.get("ok") is not True]
    rule = cfg["chain"]
    optional_names = set(rule.get("optional_nodes", [])) - set(rule["required_nodes"])
    optional_bad = [node for node in bad if node.get("name") in optional_names]
    required_bad = [node for node in bad if node.get("name") not in optional_names]
    response_ok = payload.get("ok") is True or (payload.get("ok") is False and
                  optional_bad and not required_bad and not payload.get("error"))
    ok = (response_ok and len(chain) >= int(rule["minimum_nodes"])
          and all(name in names for name in rule["required_nodes"])
          and (not rule["require_all_nodes_ok"] or not required_bad))
    return _result(("WARN" if optional_bad else "PASS") if ok else "FAIL",
                   f"决策链{len(chain)}环节，{len(required_bad)}必需环节未就绪，{len(optional_bad)}可选环节不可用",
                   response=payload, bad_nodes=bad, optional_unavailable=optional_bad)


def run():
    checks = []
    cfg = load_config("pipeline_verification", strict=True)
    fresh = None
    def check(number, name, fn):
        try:
            result = fn()
        except Exception as exc:
            evidence = {"exception": type(exc).__name__, "message": str(exc)}
            if isinstance(exc, subprocess.TimeoutExpired):
                def decode(value):
                    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value
                evidence.update(stdout=decode(exc.stdout), stderr=decode(exc.stderr), timeout=exc.timeout)
            result = _result("FAIL", f"{type(exc).__name__}: {exc}", **evidence)
        checks.append({"n": number, "name": name, **result})
        print(f"{number}) [{result['status']}] {name}: {result['reason']}", flush=True)
        return result

    def freshness():
        nonlocal fresh
        fresh = data_freshness(resolve_cache_dir() / "bars.db")
        return _result("PASS" if fresh.get("ok") else "FAIL", fresh.get("reason") or f"最新完整交易日{fresh.get('data_date')}", freshness=fresh)
    check(1, "行情新鲜度与覆盖", freshness)
    expected_date = (fresh or {}).get("expected_date")
    check(2, "daily rank完整率与注册表", lambda: _panel_check(cfg, expected_date))
    def external():
        from factors.opportunities.scan import load_external_signals
        values = load_external_signals()
        return _result("PASS" if values else "WARN", f"外部信号命中{len(values)}，零信号不等于执行故障",
                       count=len(values), reported_dates=sorted({str(v.get("date") or "") for v in values.values()}))
    check(3, "外部因子信号", external)
    check(4, "机会池", lambda: _artifact_check("opp_pool_*.json", "opp_pool.json", "opportunities", expected_date))
    def crowding():
        path = latest_artifact(BASE / "data/factorpool/output", "crowding_*.json")
        payload = read_artifact(path)
        value = payload.get("crowding_mkt")
        actual = str(payload.get("date") or "")[:10]
        ok = value is not None and math.isfinite(float(value)) and bool(expected_date and actual == expected_date)
        return _result("PASS" if ok else "FAIL", f"拥挤度日期{actual}，值{value}", source=str(path), response=payload)
    check(5, "市场拥挤度", crowding)
    check(6, "Pitch候选", lambda: _artifact_check("pitch_v2_*.json", "pitch_v2.json", "pitch", expected_date))
    check(7, "强因子证据", lambda: _strong_check(cfg, expected_date))
    def shortterm():
        from factors.opportunities.shortterm_hook import load_shortterm
        values = load_shortterm()
        rule = cfg["shortterm"]
        return _result("PASS" if values else "WARN", f"短线因子命中{len(values)}，缺失时不能作确认",
                       count=len(values), consecutive_down=sum(abs(v.get("consec_down") or 0) >= float(rule["consecutive_limit_threshold"]) for v in values.values()),
                       consecutive_up=sum(abs(v.get("consec_up") or 0) >= float(rule["consecutive_limit_threshold"]) for v in values.values()),
                       premium_candidates=sum((v.get("premium_rank") or 0) >= float(rule["premium_rank_threshold"]) for v in values.values()))
    check(8, "短线因子接入", shortterm)
    def extended():
        path, frame, meta = _daily(cfg)
        registry = _registry()
        columns = cfg["daily_panel"]["extended_rank_columns"]
        missing = [column for column in columns if column not in frame]
        status = ("FAIL" if cfg["daily_panel"]["require_extended_panel"] else "WARN") if missing else "PASS"
        return _result(status, f"扩展面板{len(columns)-len(missing)}/{len(columns)}列；来源{meta.get('source', 'unknown')}",
                       source=str(path), missing=missing, registry={c: registry.get(c.removesuffix("_rank")) for c in columns}, source_kind=meta.get("source"))
    check(9, "扩展面板与实际registry", extended)
    check(10, "数据一致性（完整子进程证据）", lambda: _consistency(cfg))
    check(11, "实盘裁决", lambda: _live_validation(cfg))
    check(12, "决策链", lambda: _chain(cfg))
    failed = [item for item in checks if item["status"] == "FAIL"]
    warnings = [item for item in checks if item["status"] == "WARN"]
    result = {"ts": datetime.now().isoformat(timespec="seconds"), "status": "failed" if failed else "success",
              "n_checks": len(checks), "n_failed": len(failed), "n_warnings": len(warnings), "checks": checks,
              "read_only_sources": True}
    path = _path(cfg["artifacts"]["report_directory"]) / f"pipeline_verification_{datetime.now():%Y%m%d_%H%M%S_%f}.json"
    result["artifact"] = str(path)
    atomic_json(path, result)
    return result


def main():
    try:
        result = run()
    except Exception as exc:
        print(json.dumps({"status": "failed", "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 1
    print(json.dumps({k: result[k] for k in ("status", "n_checks", "n_failed", "n_warnings", "artifact")}, ensure_ascii=False))
    return 1 if result["n_failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
