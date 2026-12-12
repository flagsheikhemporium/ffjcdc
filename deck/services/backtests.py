# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Persisted, bounded backtest commands. Reads never run a backtest.

request_id is mandatory and binds to normalized parameters forever. A lost POST
response can be recovered through a GET using that same ID, without resubmitting.
The detached worker enforces its own deadline even if the HTTP server restarts.
"""
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path

from data.config import load_config
from data.pipeline_runtime import atomic_json, process_lock

BASE = Path(__file__).resolve().parents[2]
TERMINAL = {"succeeded", "failed", "timed_out", "interrupted"}
_LOCK = threading.Lock()


class JobError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _now():
    return datetime.now(timezone.utc).isoformat()


def json_safe(value):
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    return value


def settings():
    cfg = load_config("backtest_jobs", strict=True)
    runtime, form = cfg["runtime"], cfg["form"]
    for field in ("max_active", "timeout_seconds", "startup_timeout_seconds", "poll_interval_seconds", "request_timeout_ms"):
        if isinstance(runtime[field], bool) or not math.isfinite(float(runtime[field])) or float(runtime[field]) <= 0:
            raise ValueError("回测任务运行设置必须为正数: " + field)
    if int(runtime["max_active"]) != float(runtime["max_active"]):
        raise ValueError("max_active 必须为正整数")
    for field in ("topn", "stocks"):
        limits = form["limits"][field]
        if not 0 < int(limits["min"]) <= int(limits["max"]) or int(limits["step"]) < 1:
            raise ValueError("回测参数边界无效: " + field)
    return cfg


def catalog():
    from backtest.bt_runner import list_strategies
    cfg = settings()
    return {"ok": True, "strategies": list_strategies(), "form": cfg["form"],
            "runtime": {k: cfg["runtime"][k] for k in
                        ("timeout_seconds", "poll_interval_seconds", "request_timeout_ms", "max_active")}}


def _directory(cfg):
    path = (BASE / cfg["runtime"]["output_dir"]).resolve()
    if not path.is_relative_to((BASE / "output").resolve()):
        raise ValueError("回测任务目录必须位于项目 output 内")
    return path


def _run_id(request_id):
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", request_id):
        raise JobError("request_id 必须是 8–128 位字母、数字、下划线或短横线")
    return hashlib.sha256(request_id.encode()).hexdigest()


def _parameters(body, cfg):
    from backtest.bt_runner import list_strategies
    strategies = list_strategies()
    strategy = body.get("strategy")
    if not isinstance(strategy, str) or strategy not in strategies or strategies[strategy].get("instant") is False:
        raise JobError("请选择目录中支持即时执行的策略")
    defaults = {**cfg["form"]["defaults"], **(strategies[strategy].get("defaults") or {})}
    params = {"strategy": strategy}
    for field in ("topn", "stocks"):
        raw = body.get(field, defaults[field])
        if isinstance(raw, bool) or not re.fullmatch(r"\d+", str(raw)):
            raise JobError(field + " 必须是整数")
        value = int(raw)
        limits = cfg["form"]["limits"][field]
        if not int(limits["min"]) <= value <= int(limits["max"]):
            raise JobError(field + " 超出配置允许范围")
        params[field] = value
    for field in ("start", "end"):
        value = body.get(field, defaults[field])
        try:
            parsed = date.fromisoformat(value)
            if parsed.isoformat() != value:
                raise ValueError()
        except (TypeError, ValueError):
            raise JobError(field + " 必须是 YYYY-MM-DD")
        params[field] = value
    if params["start"] > params["end"]:
        raise JobError("开始日期不能晚于结束日期")
    return params


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _reconcile(path, cfg):
    job = _read(path)
    # A launch may fail before the worker can set running. Never rerun it.
    if job["state"] == "queued" and time.time() - job["created_epoch"] > float(cfg["runtime"]["startup_timeout_seconds"]):
        job.update(state="interrupted", error="任务未能启动；请检查服务日志后使用新的请求编号", finished_at=_now())
        atomic_json(path, job)
    elif job["state"] == "running":
        try:
            os.kill(int(job["pid"]), 0)
        except ProcessLookupError:
            job.update(state="interrupted", error="回测进程已退出且未返回结果；不会自动重跑", finished_at=_now())
            atomic_json(path, job)
        except (PermissionError, OSError, KeyError):
            pass
    return job


def _public(job):
    return {k: v for k, v in job.items() if k not in {"pid", "created_epoch", "deadline_epoch"}}


def submit(body):
    if not isinstance(body, dict):
        raise JobError("请求必须是 JSON 对象")
    cfg = settings()
    request_id = body.get("request_id")
    run_id = _run_id(request_id)
    params = _parameters(body, cfg)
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
                active = sum(_reconcile(p, cfg)["state"] not in TERMINAL for p in directory.glob("*.json"))
                if active >= int(cfg["runtime"]["max_active"]):
                    raise JobError("回测任务已达并发上限，请等待已有任务结束", 429)
                job = {"run_id": run_id, "request_id": request_id, "state": "queued", "params": params,
                       "created_at": _now(), "created_epoch": time.time(),
                       "max_active": int(cfg["runtime"]["max_active"]),
                       "timeout_seconds": float(cfg["runtime"]["timeout_seconds"])}
                atomic_json(path, job)
                try:
                    process = subprocess.Popen([sys.executable, "-B", "-m", "deck.services.backtest_worker", str(path)],
                                               cwd=BASE, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                               stderr=subprocess.DEVNULL, start_new_session=(os.name != "nt"))
                    threading.Thread(target=process.wait, daemon=True).start()
                except Exception as exc:
                    job.update(state="failed", error="回测进程启动失败: " + type(exc).__name__, finished_at=_now())
                    atomic_json(path, job)
                return {"ok": True, "deduplicated": False, "job": _public(job)}
        except RuntimeError as exc:
            raise JobError("已有请求正在提交回测，请稍后查询状态", 409) from exc


def status(run_id=None, request_id=None):
    cfg = settings()
    if request_id is not None:
        run_id = _run_id(request_id)
    if not isinstance(run_id, str) or not re.fullmatch(r"[a-f0-9]{64}", run_id):
        raise JobError("run_id 无效")
    path = _directory(cfg) / (run_id + ".json")
    if not path.exists():
        raise JobError("没有找到该请求；查询不会创建任务", 404)
    return {"ok": True, "job": _public(_reconcile(path, cfg))}
