# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Start the shared pipeline once, without interrupting other writers."""
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
from data.pipeline_runtime import PipelineBusy, atomic_json, process_lock

LOGS = BASE / "logs"
PY = sys.executable


def _pid_alive(pid, ts=None):
    if not pid:
        return False
    try:
        import psutil
        proc = psutil.Process(int(pid))
        parts = proc.cmdline()
        worker = str(BASE / "data/manual_update_worker.py")
        return worker in parts and (not ts or str(ts) in parts)
    except ImportError:
        try:
            os.kill(int(pid), 0)
            return True
        except PermissionError:
            return True
        except (ProcessLookupError, ValueError, TypeError):
            return False
    except Exception as exc:
        # An inaccessible live process must never authorize a second writer.
        return type(exc).__name__ in {"AccessDenied", "PermissionError"}


def _lock_held():
    """Probe the kernel guard without writing its owner marker."""
    guard = BASE / "data/logs/daily_pipeline.lock.guard"
    try:
        handle = guard.open("r+b")
    except FileNotFoundError:
        return False
    except OSError:
        return True
    with handle:
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return True
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    return False


def _states():
    states = []
    for path in LOGS.glob("manual_update_2*.json"):
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(state, dict):
                states.append(state)
        except (OSError, ValueError):
            continue
    # Completion wins within a run even if a launch acknowledgement arrives late.
    return sorted(states, key=lambda st: (str(st.get("ts", "")),
                  bool(st.get("finished_at")), st.get("status") != "starting"))


def _latest_state():
    states = _states()
    return states[-1] if states else {}


def check_busy():
    st = _latest_state()
    if st.get("status") in {"running", "starting"}:
        if _pid_alive(st.get("pid"), st.get("ts")):
            return True, f"手动更新运行中（{st.get('started_at', '')} 启动）", st
        if st.get("status") == "starting" and time.time() - st.get("launch_epoch", 0) < 10:
            return True, "手动更新初始化中", st
    if _lock_held():
        return True, "数据管道正在运行，请待当前任务完成后重试", st
    return False, "", {}


def start():
    LOGS.mkdir(parents=True, exist_ok=True)
    try:
        with process_lock(LOGS / "manual_update_start.lock"):
            busy, reason, _ = check_busy()
            if busy:
                return {"ok": False, "reason": reason}
            # The worker acquires the same guard; if an automatic task wins
            # the subsequent race, the worker records a skip without writing.
            with process_lock(BASE / "data/logs/daily_pipeline.lock"):
                pass
            ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            path = LOGS / f"manual_update_{ts}_launch.json"
            state = {"status": "starting", "ts": ts, "launch_epoch": time.time(),
                     "started_at": datetime.now().isoformat(timespec="seconds")}
            bootstrap = LOGS / f"manual_update_{ts}_bootstrap.log"
            state["bootstrap_log"] = bootstrap.name
            atomic_json(path, state)
            try:
                with bootstrap.open("a", encoding="utf-8") as stream:
                    proc = subprocess.Popen(
                        [PY, "-X", "utf8", str(BASE / "data/manual_update_worker.py"), ts],
                        cwd=str(BASE), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        start_new_session=os.name != "nt", stdout=stream, stderr=stream)
            except Exception as exc:
                state.update(status="failed", error=f"启动失败: {exc}",
                             finished_at=datetime.now().isoformat(timespec="seconds"))
                atomic_json(path, state)
                return {"ok": False, "reason": state["error"]}
            state.update(status="running", pid=proc.pid)
            atomic_json(path, state)
            return {"ok": True, "ts": ts, "pid": proc.pid,
                    "note": "手动全域更新已提交，执行进度和结果见更新状态"}
    except PipelineBusy:
        return {"ok": False, "reason": "数据管道或另一触发正在运行，请稍后重试"}
    except Exception as exc:
        return {"ok": False, "reason": f"启动失败: {exc}"}


def status():
    busy, reason, detail = check_busy()
    states = _states()
    completed = [st for st in states if st.get("finished_at")]
    last = completed[-1] if completed else {}
    latest = states[-1] if states else {}
    if not busy and latest.get("status") in {"running", "starting"}:
        last = {**latest, "status": "interrupted", "reason": "工作进程已退出且未留下完成结果"}
    logs = sorted(LOGS.glob("manual_update_2*.log"), key=lambda p: p.stat().st_mtime)
    log_tail = []
    if logs:
        try:
            log_tail = logs[-1].read_text(encoding="utf-8", errors="replace").splitlines()[-20:]
        except OSError:
            pass
    return {"busy": busy, "reason": reason,
            "running_since": detail.get("started_at") if busy else None,
            "last": last, "log_tail": log_tail,
            "ts": time.strftime("%Y-%m-%d %H:%M:%S")}


if __name__ == "__main__":
    print(json.dumps(status(), ensure_ascii=False, indent=1)[:600])
