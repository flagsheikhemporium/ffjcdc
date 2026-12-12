# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""One explicitly submitted job. Its watchdog survives HTTP server restarts."""
import json
import os
import signal
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path

from data.pipeline_runtime import PipelineBusy, atomic_json, process_lock
from deck.services.backtests import TERMINAL, _now, json_safe


def execute(path, runner=None):
    path = Path(path)
    job = json.loads(path.read_text(encoding="utf-8"))
    # Kernel-owned slots enforce the limit even across server restarts or a
    # delayed worker start. A corrupt/stale status cannot bypass this bound.
    with ExitStack() as stack:
        try:
            stack.enter_context(process_lock(path.with_suffix(".run.lock")))
        except PipelineBusy:
            return
        job = json.loads(path.read_text(encoding="utf-8"))
        if job["state"] in TERMINAL:
            return
        for slot in range(job["max_active"]):
            try:
                stack.enter_context(process_lock(path.parent / (".worker-slot-" + str(slot) + ".lock")))
                break
            except PipelineBusy:
                continue
        else:
            job.update(state="failed", error="回测进程槽位已满；不会自动重跑", finished_at=_now())
            atomic_json(path, job)
            return
        _execute(path, job, runner)


def _execute(path, job, runner):
    done = threading.Event()
    write_lock = threading.Lock()
    job.update(state="running", pid=os.getpid(), started_at=_now(),
               deadline_epoch=time.time() + job["timeout_seconds"])
    atomic_json(path, job)

    def watchdog():
        if done.wait(job["timeout_seconds"]):
            return
        with write_lock:
            if done.is_set():
                return
            job.update(state="timed_out", error="超过任务配置时限，已终止；不会自动重跑", finished_at=_now())
            atomic_json(path, job)
            if os.name != "nt":
                os.killpg(os.getpgrp(), signal.SIGTERM)
            else:
                os._exit(124)

    threading.Thread(target=watchdog, daemon=True).start()
    try:
        if runner is None:
            from backtest.bt_runner import run_backtest
            runner = run_backtest
        result = runner(**job["params"])
        result = json_safe(result)
        state, error = "succeeded", None
    except Exception as exc:
        result, state, error = None, "failed", str(exc)[:500]
    with write_lock:
        done.set()
        job.update(state=state, finished_at=_now())
        if result is not None:
            job["result"] = result
        if error:
            job["error"] = error
        atomic_json(path, job)


if __name__ == "__main__":
    execute(sys.argv[1])
