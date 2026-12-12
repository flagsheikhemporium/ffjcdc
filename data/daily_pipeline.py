# free signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""Daily data pipeline shared by the scheduler and manual update worker."""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

# Scheduled Windows runs retain the existing no-console behavior.
if os.name == "nt":
    try:
        import ctypes
        window = ctypes.windll.kernel32.GetConsoleWindow()
        if window:
            ctypes.windll.user32.ShowWindow(window, 0)
    except Exception:
        pass

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from data.cache import CACHE_DIR, minute_download_root
from data.config import load_config
from data.automation_runtime import run_bounded
from data.pipeline_runtime import (PipelineBusy, atomic_json, data_freshness,
                                   normalize_result, pipeline_summary, process_lock,
                                   step_result)

PY = sys.executable


def resolve_minute_dir():
    """Find the most recent downloaded incremental directory, without a dated fallback."""
    root = minute_download_root()
    candidates = []
    if root.exists():
        for folder in root.glob("**/每日数据"):
            if folder.is_dir() and any(folder.glob("*.7z")):
                candidates.append(folder)
    return str(max(candidates, key=lambda path: path.stat().st_mtime)) if candidates else ""


DEFAULT_MINUTE_DIR = resolve_minute_dir()


def log(message):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}", flush=True)


def _log_tail(path, limit=65536):
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        handle.seek(max(0, handle.tell() - limit))
        return handle.read().decode("utf-8", errors="replace").strip()


def _failure_reason(output, errors):
    # Scheduler summaries can span many lines; their closing braces are not a
    # useful failure description. Keep the full streams and expose real causes.
    decoder = json.JSONDecoder()
    for match in reversed(list(re.finditer(r"(?m)^\{", output))):
        try:
            payload, _ = decoder.raw_decode(output[match.start():])
            causes = payload.get("errors") or payload.get("error")
            if causes:
                return " | ".join(map(str, causes))[:1200] if isinstance(causes, list) else str(causes)[:1200]
        except (ValueError, AttributeError):
            continue
    return " | ".join((errors or output).splitlines()[-3:])[:1200]


def run_step(name, cmd, timeout=3600):
    """Preserve complete streams and bound this command's own process group."""
    log(f"▶ {name} ...")
    started = time.monotonic()
    directory = BASE / "logs/pipeline_steps"
    directory.mkdir(parents=True, exist_ok=True)
    stem = datetime.now().strftime("%Y%m%d_%H%M%S_%f") + "_" + re.sub(r"[^\w-]+", "_", name)[:60]
    out_path, err_path = directory / (stem + ".out.log"), directory / (stem + ".err.log")
    try:
        with open(out_path, "w", encoding="utf-8") as output_handle, open(err_path, "w", encoding="utf-8") as error_handle:
            proc = run_bounded(cmd, cwd=str(BASE), timeout=timeout,
                               stdout=output_handle, stderr=error_handle)
        output, errors = _log_tail(out_path), _log_tail(err_path)
        reason = _failure_reason(output, errors) if proc.returncode else " | ".join(output.splitlines()[-3:])[:1200]
        result = step_result(name, "success" if proc.returncode == 0 else "failed",
                             reason, returncode=proc.returncode)
    except subprocess.TimeoutExpired:
        result = step_result(name, "failed", f"超时（{timeout}s），本任务进程组已回收", returncode=None, timed_out=True)
    except Exception as exc:
        result = step_result(name, "failed", str(exc)[:300], returncode=None)
    result["duration_seconds"] = round(time.monotonic() - started, 2)
    result.update(stdout_log=str(out_path.relative_to(BASE)), stderr_log=str(err_path.relative_to(BASE)))
    log(f"  {'✓' if result else '✗'} {name}: {result['status']} | {result['reason']}")
    return result


def health_check():
    """Read-only integrity and real data-date inspection."""
    import sqlite3
    db = CACHE_DIR / "bars.db"
    with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=3) as con:
        duplicate = con.execute("SELECT COUNT(*) FROM (SELECT code,date,adjust,COUNT(*) c "
                                "FROM daily_bar GROUP BY code,date,adjust HAVING c>1)").fetchone()[0]
        latest = con.execute("SELECT MAX(date) FROM daily_bar WHERE adjust='qfq'").fetchone()[0]
        legacy = con.execute("SELECT COUNT(DISTINCT code) FROM daily_bar WHERE date=? "
                             "AND adjust='qfq' AND (code LIKE 'sh.%' OR code LIKE 'sz.%')", (latest,)).fetchone()[0]
    return step_result("数据健康巡检", "success" if latest and not duplicate and not legacy else "failed",
                       f"最新={latest}，重复={duplicate}，旧代码格式={legacy}", data_date=latest)


def execute_pipeline(args, steps):
    """One dependency order for both manual and scheduled updates."""
    def record(name, function):
        try:
            result = normalize_result(name, function())
        except Exception as exc:
            result = step_result(name, "failed", str(exc)[:300])
        steps.append(result)
        return result

    def run(name, script, *arguments, timeout=1800):
        return record(name, lambda: run_step(name, [PY, "-X", "utf8", str(BASE / script), *arguments], timeout))

    def skip(name, reason):
        steps.append(step_result(name, "skipped", reason))

    run("数据源健康预检", "data/check_data_sources.py", timeout=90)
    minute_dir = Path(args.minute_dir) if args.minute_dir else None
    if minute_dir and minute_dir.is_dir() and any(minute_dir.glob("*.7z")):
        run("分钟 7z 增量 → parquet", "data/convert_7z_to_parquet.py", "--dir", str(minute_dir), timeout=7200)
    else:
        skip("分钟 7z 增量 → parquet", "未发现分钟7z增量目录，请配置分钟数据源")

    source_config = load_config("daily_sources", strict=True)
    source_timeout = float(source_config["run_budget_s"]) + float(source_config["pipeline_timeout_grace_s"])
    run("日线增量", "data/daily_sources.py", "--allow-pipeline-lock", timeout=source_timeout)
    run("沪深300指数刷新", "data/fetch_index_daily.py", timeout=120)
    run("择时红绿灯", "data/traffic_light.py", timeout=120)
    scheduler = "data/factorpool/core/scheduler.py"
    if (BASE / scheduler).exists():
        run("因子池评分补跑（C5 保底）", scheduler, "daily", "--allow-pipeline-lock", timeout=2700)
    else:
        skip("因子池评分补跑（C5 保底）", "可选因子池scheduler未安装")
    run("策略/因子演进巡检", "strategy/evolution_monitor.py", timeout=300)
    market_products = "data/factorpool/market_products.py"
    if (BASE / market_products).exists():
        run("市场三件套(温度/宽度/拥挤度)", market_products, timeout=600)
    else:
        skip("市场三件套(温度/宽度/拥挤度)", "市场三件套生成器不存在")
    record("数据健康巡检", health_check)

    now = datetime.now()
    parquet = BASE / "data/minute/incr_parquet"
    zipped = minute_download_root() / "1m_price_zip"
    has_minute = ((parquet.exists() and any(parquet.glob("*.parquet"))) or
                  (zipped.exists() and any(zipped.glob("*.zip"))))
    if has_minute:
        run("竞价强度信号", "factors/opportunities/auction_strength.py", "--start",
            (now - timedelta(days=95)).strftime("%Y-%m"), "--end", now.strftime("%Y-%m"))
    else:
        skip("竞价强度信号", "分钟数据源缺失")

    # Consumers must see this run's timing before building cards, layers and signals.
    run("新择时系统（适合买入判断）", "factors/policy/timing_system.py", timeout=300)
    if not args.skip_scan:
        run("机会扫描 --pitch", "factors/opportunities/scan.py", "--pitch")
        run("Pitch v2 Deck", "factors/opportunities/pitch_v2.py")
        run("科技线 Pitch v3", "factors/opportunities/tech_pitch_v3.py")
    else:
        skip("机会扫描/Pitch", "由--skip-scan显式跳过")
    run("三层池（观察/候选/决策）", "strategy/pool_layers.py")
    signal_script = "report/daily_signal.py"
    if (BASE / signal_script).exists():
        run("今日信号（择时/审计）", signal_script)
    else:
        skip("今日信号（择时/审计）", "report/daily_signal.py缺失")
    run("组合风控（集中度/行业上限）", "risk/position_monitor.py", timeout=300)
    run("远期池 T+1 填充", "factors/opportunities/pitch_track.py")
    run("突破监控", "factors/opportunities/breakout_monitor.py")
    run("持仓同步（deck_decisions → portfolio）", "strategy/portfolio.py", "--sync", timeout=300)
    try:
        from strategy.portfolio import _load
        holding = any(position.get("status") == "holding" for position in _load().get("positions", []))
    except Exception as exc:
        steps.append(step_result("持仓读取", "failed", str(exc)[:300]))
        holding = False
    if holding:
        run("实盘止损扫描", "risk/position_stop_check.py", timeout=600)
        run("实盘止盈扫描", "risk/take_profit_check.py", timeout=600)
    else:
        skip("实盘止损/止盈扫描", "无holding持仓或持仓不可读")
    run("管道落地验证", "data/verify_day_pipeline.py", timeout=300)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--minute-dir", default=DEFAULT_MINUTE_DIR)
    parser.add_argument("--skip-scan", action="store_true")
    args = parser.parse_args(argv)
    steps = []
    started = datetime.now().isoformat(timespec="seconds")
    state = {"started_at": started}
    try:
        with process_lock(BASE / "data/logs/daily_pipeline.lock"):
            if datetime.now().weekday() >= 5:
                steps.append(step_result("每日管道", "skipped", "周末跳过"))
            else:
                execute_pipeline(args, steps)
            freshness = data_freshness(CACHE_DIR / "bars.db")
            if not freshness["ok"]:
                steps.append(step_result("行情新鲜度", "failed", freshness["reason"]))
            state.update(pipeline_summary(steps, freshness))
    except PipelineBusy as exc:
        state.update(status="skipped", reason=str(exc), steps=[], failed_steps=[], skipped_steps=["每日管道"])
    except Exception as exc:
        state.update(status="failed", error=str(exc)[:300], steps=steps,
                     failed_steps=[step["name"] for step in steps if step["status"] == "failed"])
    state["finished_at"] = datetime.now().isoformat(timespec="seconds")
    path = BASE / "logs" / f"daily_pipeline_{datetime.now():%Y%m%d_%H%M%S_%f}.json"
    atomic_json(path, state)
    log(f"=== 每日数据管道 {state['status']}（实际行情日期: {state.get('data_date') or '未知'}）===")
    return 0 if state["status"] in {"done", "skipped"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
