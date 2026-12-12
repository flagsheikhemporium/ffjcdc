# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Bounded, idempotent exports of explicitly permitted user/derived summaries.

This module never opens market databases and never copies an arbitrary artifact.
Configured columns can select from the domain allowlist, never expand it.
"""
import hashlib
import html
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from data.artifacts import latest_artifact, read_artifact
from data.config import load_config
from data.pipeline_runtime import PipelineBusy, atomic_json, process_lock

BASE = Path(__file__).resolve().parents[2]
TERMINAL = {"succeeded", "failed", "timed_out", "interrupted"}
_LOCK = threading.Lock()
# Security schema, not a data registry: configuration cannot grant raw-data access.
_FIELDS = {
    "decisions": frozenset(("code", "name", "action", "date", "ts", "note")),
    "audit": frozenset(("id", "category", "name", "status")),
    "research": frozenset(("name", "strategy", "generated_at", "start", "end", "verdict", "active_sessions", "calendar_days", "requires_rerun")),
    "parameters": frozenset(("parameter", "value")),
}
_FORMATS = {"xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "html": "text/html; charset=utf-8"}
_PARAMETERS = frozenset(("execution.commission_per_side", "execution.slippage_per_side", "execution.stamp_duty_sell",
                         "execution.min_listing_sessions", "execution.warmup_calendar_days", "execution.limit_tolerance",
                         "acceptance.min_sessions", "acceptance.min_calendar_days", "acceptance.min_sharpe",
                         "acceptance.turnover_start", "acceptance.daily_execution_is_approximate"))


class JobError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _now():
    return datetime.now(timezone.utc).isoformat()


def settings():
    cfg = load_config("export_jobs", strict=True)
    runtime = cfg["runtime"]
    for key in ("max_active", "timeout_seconds", "startup_timeout_seconds", "poll_interval_seconds", "request_timeout_ms", "max_rows", "research_limit"):
        value = runtime[key]
        if isinstance(value, bool) or not 0 < float(value) < float("inf"):
            raise ValueError("导出配置必须为正数: " + key)
    for key in ("max_active", "max_rows", "research_limit"):
        if int(runtime[key]) != float(runtime[key]):
            raise ValueError(key + " 必须是整数")
    keys = set()
    for fmt in cfg["formats"]:
        if fmt["key"] not in _FORMATS or fmt["extension"] != fmt["key"] or fmt["key"] in keys:
            raise ValueError("导出格式配置无效")
        keys.add(fmt["key"])
    if not keys:
        raise ValueError("未启用导出格式")
    section_keys = set()
    for section in cfg["sections"]:
        key = section["key"]
        if key not in _FIELDS or key in section_keys or not section["columns"] or not set(section["columns"]) <= _FIELDS[key]:
            raise ValueError("导出字段超出许可范围")
        section_keys.add(key)
    if not set(cfg["parameter_paths"]) <= _PARAMETERS:
        raise ValueError("配置摘要字段超出许可范围")
    return cfg


def catalog():
    cfg = settings()
    return {"ok": True, "formats": cfg["formats"], "title": cfg["title"], "scope_notice": cfg["scope_notice"],
            "runtime": {key: cfg["runtime"][key] for key in ("poll_interval_seconds", "request_timeout_ms", "timeout_seconds", "max_active")}}


def _directory(cfg, key="jobs_dir"):
    root = BASE.resolve()
    output = (root / "output").resolve()
    path = (root / cfg["runtime"][key]).resolve()
    if not output.is_relative_to(root) or not path.is_relative_to(output) or path == output:
        raise ValueError("导出目录必须位于项目 output 子目录内")
    return path


def _run_id(request_id):
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", request_id):
        raise JobError("request_id 必须为 8–128 位字母、数字、下划线或短横线")
    return hashlib.sha256(request_id.encode()).hexdigest()


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _public(job):
    return {key: value for key, value in job.items() if key not in {"pid", "created_epoch", "deadline_epoch", "worker_create_time"}}


def _reconcile(path, cfg):
    job = _read(path)
    if job["state"] in TERMINAL:
        return job
    if job["state"] == "queued" and time.time() - job["created_epoch"] <= float(cfg["runtime"]["startup_timeout_seconds"]):
        return job
    # A running worker owns this lock until it publishes its terminal state.
    # Status readers cannot overwrite a freshly completed result with old state.
    try:
        with process_lock(path.with_suffix(".run.lock")):
            job = _read(path)
            if job["state"] == "running":
                job.update(state="interrupted", error="导出进程已退出；不会自动重跑", finished_at=_now())
                atomic_json(path, job)
            elif job["state"] == "queued" and time.time() - job["created_epoch"] > float(cfg["runtime"]["startup_timeout_seconds"]):
                job.update(state="interrupted", error="导出任务未能启动；不会自动重跑", finished_at=_now())
                atomic_json(path, job)
    except PipelineBusy:
        return _read(path)
    return job


def submit(body):
    if not isinstance(body, dict):
        raise JobError("请求必须是 JSON 对象")
    cfg = settings()
    request_id = body.get("request_id")
    run_id = _run_id(request_id)
    fmt = body.get("format")
    if not isinstance(fmt, str) or fmt not in {item["key"] for item in cfg["formats"]}:
        raise JobError("请选择目录中启用的导出格式")
    params = {"format": fmt}
    directory = _directory(cfg)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (run_id + ".json")
    with _LOCK:
        try:
            with process_lock(directory / ".submit.lock"):
                if path.exists():
                    job = _reconcile(path, cfg)
                    if job["params"] != params:
                        raise JobError("相同 request_id 已绑定不同参数", 409)
                    return {"ok": True, "deduplicated": True, "job": _public(job)}
                if sum(_reconcile(p, cfg)["state"] not in TERMINAL for p in directory.glob("*.json")) >= int(cfg["runtime"]["max_active"]):
                    raise JobError("导出任务已达并发上限", 429)
                job = {"run_id": run_id, "request_id": request_id, "params": params, "state": "queued",
                       "created_at": _now(), "created_epoch": time.time(),
                       "timeout_seconds": float(cfg["runtime"]["timeout_seconds"]), "max_active": int(cfg["runtime"]["max_active"])}
                atomic_json(path, job)
                try:
                    process = subprocess.Popen([sys.executable, "-B", "-m", "deck.services.export_worker", str(path)],
                                               cwd=BASE, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                               stderr=subprocess.DEVNULL, start_new_session=(os.name != "nt"))
                    threading.Thread(target=process.wait, daemon=True).start()
                except Exception as exc:
                    job.update(state="failed", error="导出进程启动失败: " + type(exc).__name__, finished_at=_now())
                    atomic_json(path, job)
                return {"ok": True, "deduplicated": False, "job": _public(job)}
        except PipelineBusy as exc:
            raise JobError("已有导出请求正在提交，请稍后查询状态", 409) from exc


def status(run_id=None, request_id=None):
    cfg = settings()
    if request_id is not None:
        derived = _run_id(request_id)
        if run_id is not None and run_id != derived:
            raise JobError("run_id 与 request_id 不一致")
        run_id = derived
    if not isinstance(run_id, str) or not re.fullmatch(r"[a-f0-9]{64}", run_id):
        raise JobError("需要有效的 run_id 或 request_id")
    path = _directory(cfg) / (run_id + ".json")
    if not path.is_file():
        raise JobError("导出任务不存在", 404)
    return {"ok": True, "job": _public(_reconcile(path, cfg))}


def _scalar(value):
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    return None


def _source(base, sub, pattern, fixed=None):
    path = latest_artifact(base / sub, pattern, fixed)
    if path is None:
        return None, None
    if not path.resolve().is_relative_to((base / sub).resolve()):
        raise ValueError("摘要来源路径越界")
    return read_artifact(path), path.name


def collect(cfg):
    """Project only permissioned scalar fields, never arbitrary nested values."""
    base = BASE.resolve()
    limit = int(cfg["runtime"]["max_rows"])
    rows = {key: [] for key in _FIELDS}
    evidence = []
    enabled = {section["key"] for section in cfg["sections"]}
    if "decisions" in enabled:
        data, source = _source(base, "logs", "deck_decisions_*.json", "deck_decisions.json")
        if data is not None:
            if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
                raise ValueError("审批记录结构无效")
            rows["decisions"] = data[-limit:]
        evidence.append({"section": "decisions", "source": source, "available": data is not None,
                         "truncated": isinstance(data, list) and len(data) > limit})
    if "audit" in enabled:
        data, source = _source(base, "report", "data_audit_report_*.json", "data_audit_report.json")
        if data is not None:
            if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                raise ValueError("审计摘要结构无效")
            rows["audit"] = [row for row in data["items"] if isinstance(row, dict)][:limit]
        evidence.append({"section": "audit", "source": source, "available": data is not None,
                         "truncated": isinstance(data, dict) and len(data.get("items", [])) > limit})
    if "research" in enabled:
        from backtest.bt_report import load_archive
        directory = base / "output" / "backtest_archive"
        if not directory.resolve().is_relative_to((base / "output").resolve()):
            raise ValueError("研究摘要来源路径越界")
        paths = sorted(directory.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for path in paths[:min(limit, int(cfg["runtime"]["research_limit"]))]:
            if not path.resolve().is_relative_to(directory.resolve()):
                raise ValueError("研究摘要文件路径越界")
            # Share the current acceptance view with the backtest page. Legacy
            # archives must not recover an obsolete "有效" label in an export.
            data = load_archive(path)
            if not isinstance(data, dict):
                raise ValueError("研究摘要结构无效")
            params = data.get("params") or {}
            acceptance = data.get("acceptance") or {}
            if not isinstance(params, dict) or not isinstance(acceptance, dict):
                raise ValueError("研究验收结构无效")
            rows["research"].append({"name": data.get("name"), "strategy": data.get("strategy"),
                "generated_at": data.get("generated_at"), "start": params.get("start"), "end": params.get("end"),
                "verdict": acceptance.get("verdict") or data.get("verdict"), "active_sessions": acceptance.get("active_sessions"),
                "calendar_days": acceptance.get("calendar_days"), "requires_rerun": data.get("requires_rerun")})
        evidence.append({"section": "research", "available": bool(paths), "truncated": len(paths) > len(rows["research"])})
    if "parameters" in enabled:
        backtest = load_config("backtest", strict=True)
        # These are code/acceptance settings, not credentials, assets or prices.
        for path in cfg["parameter_paths"]:
            section, key = path.split(".", 1)
            value = (backtest.get(section) or {}).get(key)
            if _scalar(value) is not None:
                rows["parameters"].append({"parameter": path, "value": value})
        evidence.append({"section": "parameters", "source": "backtest configuration", "available": True})
    sections = []
    for section in cfg["sections"]:
        projected = [{key: _scalar(row.get(key)) for key in section["columns"]} for row in rows[section["key"]]]
        sections.append({**section, "rows": projected})
    return {"title": cfg["title"], "notice": cfg["scope_notice"], "generated_at": _now(), "sections": sections, "evidence": evidence}


def _text(value):
    return "" if value is None else str(value)


def generate(params, run_id, cfg=None):
    cfg = cfg or settings()
    fmt = params["format"]
    if not re.fullmatch(r"[a-f0-9]{64}", run_id) or fmt not in {f["key"] for f in cfg["formats"]}:
        raise ValueError("导出任务参数无效")
    report = collect(cfg)
    directory = _directory(cfg, "output_dir")
    # Download policy uses this explicit namespace.
    if directory != (BASE / "output" / "exports").resolve():
        raise ValueError("导出产物目录必须为 output/exports")
    directory.mkdir(parents=True, exist_ok=True)
    filename = "export_" + run_id + "." + fmt
    fd, temporary = tempfile.mkstemp(prefix=".export-", suffix="." + fmt, dir=directory)
    os.close(fd)
    try:
        if fmt == "xlsx":
            from openpyxl import Workbook
            from openpyxl.styles import Font, PatternFill
            workbook = Workbook()
            info = workbook.active
            info.title = "说明"
            for row in ((report["title"],), (report["notice"],), (report["generated_at"],), ("section", "source", "available", "truncated")):
                info.append(row)
            for item in report["evidence"]:
                info.append([_text(item.get(k)) for k in ("section", "source", "available", "truncated")])
            for section in report["sections"]:
                sheet = workbook.create_sheet(section["key"])
                sheet.append(section["columns"])
                for row in section["rows"]:
                    sheet.append([row.get(k) for k in section["columns"]])
                sheet.freeze_panes = "A2"
                sheet.auto_filter.ref = sheet.dimensions
            for sheet in workbook:
                for cells in sheet:
                    for cell in cells:
                        # Force strings as text so formula-like user notes stay inert.
                        if isinstance(cell.value, str):
                            cell.data_type = "s"
                for cell in sheet[1]:
                    cell.font = Font(bold=True, color="FFFFFF")
                    cell.fill = PatternFill("solid", fgColor="16324F")
            workbook.save(temporary)
            workbook.close()
        else:
            esc = lambda value: html.escape(_text(value), quote=True)
            chunks = ['<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">',
                      '<title>' + esc(report["title"]) + '</title><style>body{font:15px system-ui;margin:32px auto;max-width:1200px;padding:0 20px;color:#19314a;background:#f4f7fa}h1{font-size:30px}section{background:white;padding:20px;margin:20px 0;overflow:auto;border-radius:12px}table{border-collapse:collapse;width:100%}td,th{text-align:left;padding:9px;border-bottom:1px solid #dde4ec;white-space:pre-wrap;overflow-wrap:anywhere}.notice{line-height:1.7}</style><h1>' + esc(report["title"]) + '</h1><p class="notice">' + esc(report["notice"]) + '</p><p>' + esc(report["generated_at"]) + '</p>']
            chunks.append('<section><h2>来源与完整性</h2><ul>')
            for item in report["evidence"]:
                chunks.append('<li>' + esc(item["section"]) + ' · ' + esc(item.get("source") or "摘要归档") + ' · ' + ('来源可用' if item["available"] else '来源缺失，未核验') + (' · 已按配置截断' if item.get("truncated") else '') + '</li>')
            chunks.append('</ul></section>')
            for section in report["sections"]:
                chunks.append('<section><h2>' + esc(section["label"]) + '</h2>')
                if not section["rows"]:
                    chunks.append('<p>无可展示记录；来源状态见完整性说明。</p>')
                else:
                    chunks.append('<table><thead><tr>' + ''.join('<th>' + esc(k) + '</th>' for k in section["columns"]) + '</tr></thead><tbody>')
                    for row in section["rows"]:
                        chunks.append('<tr>' + ''.join('<td>' + esc(row.get(k)) + '</td>' for k in section["columns"]) + '</tr>')
                    chunks.append('</tbody></table>')
                chunks.append('</section>')
            chunks.append('</html>')
            Path(temporary).write_text(''.join(chunks), encoding="utf-8")
        os.replace(temporary, directory / filename)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return {"filename": filename, "download_url": "/dl/exports/" + filename, "content_type": _FORMATS[fmt],
            "scope_notice": cfg["scope_notice"], "evidence": report["evidence"]}
