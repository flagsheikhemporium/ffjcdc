# -*- coding: utf-8 -*-
"""Bounded local inspection driver. Data refresh and factor evaluation have dedicated jobs.

--sched / --update run config/automation.yaml jobs; --notes scans local notes.
STOP.md and logs/breaker_state.json gate execution on every platform. Only an
explicit --reset removes them. --plan and --status do not change the breaker.
"""
import argparse
import hashlib
import json
import sys
import time
from datetime import datetime
from pathlib import Path

from data.automation_runtime import run_job, scheduler_state, set_windows_task, settings
from data.pipeline_runtime import PipelineBusy, atomic_json, process_lock

BASE = Path(__file__).resolve().parent
PROGRESS = BASE / "进度.md"
QUEUE = BASE / "待办队列.md"
LOG_DIR = BASE / "logs"
STOP_FILE = BASE / "STOP.md"
STATE_FILE = LOG_DIR / "breaker_state.json"
NOTES_FP_FILE = LOG_DIR / "notes_fingerprint.json"
NOTES_LOG = LOG_DIR / "notes_absorb.log"


def log(message):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}"
    print(line, flush=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with (LOG_DIR / "dev_auto.log").open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def _read_state():
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("state must be an object")
        return state
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return {"breaker": True, "reason": "熔断状态不可读取，请核查后显式reset"}


def _write_state(state):
    atomic_json(STATE_FILE, state)


def breaker_active():
    return STOP_FILE.exists() or bool(_read_state().get("breaker"))


def _set_task(enabled):
    try:
        result = set_windows_task(settings()["dev_auto"]["scheduler_key"], enabled)
    except Exception as exc:
        result = {"changed": False, "reason": f"调度切换失败: {type(exc).__name__}"}
    log(result.get("reason", f"Windows计划任务{'启用' if enabled else '禁用'}: {result['changed']}"))
    return result


def _set_breaker(reason, auto):
    ts = datetime.now().isoformat(timespec="seconds")
    STOP_FILE.write_text(f"# 熔断标记（STOP）\n\n- 触发时间：{ts}\n- 原因：{reason}\n"
                         f"- 来源：{'自动' if auto else '手动'}\n\n"
                         "> 核查原因后显式运行 `.venv/bin/python dev_auto.py --reset` 恢复。\n", encoding="utf-8")
    _write_state({"breaker": True, "reason": reason, "auto": auto, "at": ts})
    _set_task(False)
    log(f"熔断触发: {reason}；后续巡检将跳过，独立Deck守护不受影响")


def clear_breaker():
    STOP_FILE.unlink(missing_ok=True)
    STATE_FILE.unlink(missing_ok=True)
    _set_task(True)
    log("熔断已清除；调度注册/启用状态请用--status核验")


def _check_no_progress():
    cfg = settings()["dev_auto"]
    if not cfg["progress_guard_enabled"]:
        return False
    state = _read_state()
    fp = hashlib.sha256(PROGRESS.read_bytes()).hexdigest() if PROGRESS.exists() else ""
    stale = int(state.get("stale_rounds", 0)) + 1 if fp and fp == state.get("last_progress_fp") else 0
    _write_state({**state, "last_progress_fp": fp, "stale_rounds": stale})
    if stale >= int(cfg["max_stale_rounds"]):
        _set_breaker(f"连续{stale}轮开发进度无变化", auto=True)
        return True
    return False


def read_tail(path: Path, n: int = 15) -> str:
    if not path.exists():
        return "(文件不存在)"
    return "\n".join(path.read_text(encoding="utf-8").splitlines()[-n:])


def push_todo(tasks: list):
    """把 AI 待办任务写入队列（★合并模式：保留已有未完成项，去重追加，不覆盖会话维护的任务）
    ★2026-08-13 #230 修复：原只保留 `- [ ]` 行——`> ✅` 推进记录与 `- [x]` 完成项在每次链合并时
      被清空（02:11 已发生：25 条推进记录丢失）→ 保留全部非待办行（`> ` 注释/`- [x]`/说明行）"""
    existing = []
    keep_lines = []
    if QUEUE.exists():
        for line in QUEUE.read_text(encoding="utf-8").splitlines():
            if line.startswith("- [ ]"):
                existing.append(line[6:].strip())
            elif line.strip() and not line.startswith("# AI 待办队列"):
                keep_lines.append(line)   # ★保留 `> ✅` 推进记录 / `- [x]` 完成项 / 说明行
    merged, seen = [], set()
    for t in existing + tasks:
        if t not in seen:
            merged.append(t)
            seen.add(t)
    with open(QUEUE, "w", encoding="utf-8") as f:
        f.write(f"# AI 待办队列（dev_auto 合并更新 {datetime.now():%Y-%m-%d %H:%M}）\n\n"
                f"> WorkBuddy 会话读取本队列即续写开发。完成一项勾选一项。\n\n")
        if keep_lines:
            f.write("\n".join(keep_lines) + "\n\n")
        f.write("\n".join(f"- [ ] {t}" for t in merged) + "\n")
    log(f"已合并待办队列: 保留 {len(existing)} 项 + 新增 {len(merged) - len(existing)} 项 → 待办队列.md"
        f"（保留注释 {len(keep_lines)} 行）")


def append_todo(task: str) -> bool:
    """追加单个待办任务（不覆盖已有队列，避免丢会话手工更新）"""
    if QUEUE.exists():
        content = QUEUE.read_text(encoding="utf-8")
        if task in content:
            return False  # 已存在，不重复排队
        with open(QUEUE, "a", encoding="utf-8") as f:
            f.write(f"- [ ] {task}\n")
    else:
        with open(QUEUE, "w", encoding="utf-8") as f:
            f.write(f"# AI 待办队列（dev_auto 自动生成 {datetime.now():%Y-%m-%d %H:%M}）\n\n"
                    f"> WorkBuddy 会话读取本队列即续写开发。完成一项勾选一项。\n\n"
                    f"- [ ] {task}\n")
    log(f"已追加待办: {task[:60]}...")
    return True


# ---------------- 学习笔记监控（用户持续放笔记 → 自动入队吸收） ----------------

def _notes_fingerprint() -> dict:
    """计算学习文件夹全部文件的指纹 {相对路径: "大小_修改时间"}"""
    cur = {}
    cfg = settings()["dev_auto"]["notes"]
    root = (BASE / cfg["root"]).resolve()
    for pat in cfg["patterns"]:
        for d in sorted(root.glob(pat)):
            if not d.is_dir():
                continue
            for f in sorted(d.rglob("*")):
                if f.is_file() and f.suffix.lower() in cfg["extensions"]:
                    try:
                        st = f.stat()
                        cur[str(f.relative_to(root))] = f"{st.st_size}_{int(st.st_mtime)}"
                    except Exception:
                        pass
    return cur


def scan_notes() -> list:
    """扫描学习文件夹，返回新增/改动的笔记相对路径列表。

    首次运行（无指纹文件）只建立基线，不返回任何文件——
    之后每次对比基线，检测新增或修改的笔记，交给会话吸收。
    """
    cur = _notes_fingerprint()
    prev = {}
    if NOTES_FP_FILE.exists():
        try:
            prev = json.loads(NOTES_FP_FILE.read_text(encoding="utf-8"))
        except Exception:
            prev = {}

    if not prev:  # 首次：只建基线
        NOTES_FP_FILE.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"笔记监控: 首次建立基线（{len(cur)} 个文件），后续检测更新")
        return []

    new_files = [rel for rel, fp in cur.items() if prev.get(rel) != fp]
    NOTES_FP_FILE.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")

    removed = [rel for rel in prev if rel not in cur]
    if removed:
        log(f"笔记监控: 移除 {len(removed)} 个文件（{removed[:3]}...）")
    return new_files


def run_notes_check():
    """笔记监控主流程：扫描 → 新笔记入待办队列 + 记日志"""
    log("== 笔记监控 ==")
    try:
        new = scan_notes()
        if not new:
            log("笔记监控: 无新增/改动笔记")
            return
        desc = "；".join(new[:5]) + ("；..." if len(new) > 5 else "")
        task = (f"【笔记吸收】发现 {len(new)} 个学习笔记更新（{desc}）→ "
                f"读项目根目录《课程笔记_*》文件夹对应笔记，评估对 deepseek-harness-quant 的价值："
                f"有用的落地（更新 params.yaml/代码/主文档/待办），无用的忽略并说明理由")
        ok = append_todo(task)
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(NOTES_LOG, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {'入队' if ok else '已存在'} {len(new)} 个: {desc}\n")
        log(f"笔记监控: 发现 {len(new)} 个更新 → {'已入待办队列' if ok else '队列中已存在'}")
    except Exception as e:
        log(f"笔记监控异常: {e}")
        raise


# Only bounded subprocesses belong in this driver. No market download, full
# factor recomputation, generated-page rebuilding or M3 validation runs here.
def _run_update_impl(*, deadline):
    results = []
    cfg = settings()["dev_auto"]
    for job in cfg["jobs"]:
        if breaker_active():
            results.append({"name": job["id"], "status": "skipped", "reason": "熔断已生效"})
            continue
        result = run_job(job, deadline=deadline, base=BASE)
        results.append(result)
        log(f"{result['name']}: {result['status']} {result.get('reason', '')}")
        failures = sum(item["status"] == "failed" for item in results)
        if failures >= int(cfg["max_errors_per_run"]):
            _set_breaker(f"单轮任务失败{failures}次", auto=True)
    return results


def run_update():
    cfg = settings()["dev_auto"]
    started = time.monotonic()
    budget = float(cfg["run_budget_s"])
    if budget <= 0:
        raise ValueError("dev_auto.run_budget_s必须为正数")
    report = {"updated_at": datetime.now().isoformat(timespec="seconds"), "status": "skipped", "jobs": []}
    if breaker_active():
        report["reason"] = _read_state().get("reason", "STOP.md存在")
    else:
        try:
            with process_lock(BASE / cfg["run_lock"]):
                # Kernel ownership matches the daily pipeline; never expire or
                # unlink another task's marker based on mtime.
                with process_lock(BASE / "data/logs/daily_pipeline.lock"):
                    if _check_no_progress():
                        report["reason"] = "进度保护触发"
                    else:
                        report["jobs"] = _run_update_impl(deadline=started + budget)
                        if time.monotonic() >= started + budget:
                            _set_breaker(f"本轮运行预算耗尽（{budget:g}秒）", auto=True)
                            report["status"] = "failed"
                            report["reason"] = "本轮预算耗尽"
                        elif any(item["status"] == "failed" for item in report["jobs"]):
                            report["status"] = "failed"
                        elif any(item["status"] in {"issues", "skipped"} for item in report["jobs"]):
                            report["status"] = "issues"
                        else:
                            report["status"] = "success" if report["jobs"] else "skipped"
        except PipelineBusy:
            report["reason"] = "另一巡检/每日管道持有运行锁"
    report["duration_seconds"] = round(time.monotonic() - started, 3)
    atomic_json(BASE / cfg["report_file"], report)
    return report


def run_sched():
    log("== 有界巡检开始 ==")
    result = run_update()
    log(f"== 有界巡检结束: {result['status']} {result.get('reason', '')} ==")
    return result


def run_bridge():
    print(read_tail(QUEUE, 20))
    print(read_tail(PROGRESS, 10))


def run_status():
    state = _read_state()
    schedule = scheduler_state(settings()["dev_auto"]["scheduler_key"])
    print(json.dumps({"breaker_active": breaker_active(), "reason": state.get("reason"),
                      "schedule": schedule, "last_run": read_tail(LOG_DIR / "dev_auto.log", 8)}, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description="本地有界巡检；不执行行情下载或全量因子重算")
    group = parser.add_mutually_exclusive_group()
    for flag, help_text in {
        "sched": "运行配置中的有界巡检", "update": "兼容入口：运行有界巡检",
        "notes": "仅本地笔记监控", "bridge": "输出待办队列", "status": "只读查看熔断及调度状态",
        "plan": "只读输出任务及预算", "stop": "显式设置STOP，停止巡检", "reset": "显式清除熔断",
        "ui": "旧入口已停用，请走独立页面生成/每日管道",
    }.items():
        group.add_argument("--" + flag, action="store_true", help=help_text)
    args = parser.parse_args()
    if args.stop:
        _set_breaker("用户手动停止", auto=False)
    elif args.reset:
        clear_breaker()
    elif args.plan:
        print(json.dumps(settings()["dev_auto"], ensure_ascii=False, indent=2))
    elif args.status:
        run_status()
    elif args.bridge:
        run_bridge()
    elif args.ui:
        print("旧UI全量重建入口已停用；请使用独立页面生成脚本/每日管道。")
        return 1
    elif args.notes:
        if breaker_active():
            print("熔断中，笔记任务跳过")
            return 0
        try:
            with process_lock(LOG_DIR / "dev_auto_notes.lock"):
                run_notes_check()
        except PipelineBusy:
            print("另一笔记任务正在运行，本次跳过")
    elif args.update or args.sched:
        result = run_sched() if args.sched else run_update()
        # Findings remain status=issues in the report. A scheduler error means
        # the inspector itself failed, not that it found actionable data issues.
        return 2 if result["status"] == "failed" else 0
    else:
        parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
