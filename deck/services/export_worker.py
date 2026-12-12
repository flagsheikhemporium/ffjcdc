# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""One explicitly submitted export; a watchdog survives HTTP restarts."""
import json
import os
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path

from data.pipeline_runtime import PipelineBusy, atomic_json, process_lock
from deck.services import exports


def execute(path, runner=None):
    path = Path(path).resolve()
    cfg = exports.settings()
    if path.parent != exports._directory(cfg) or not __import__('re').fullmatch(r"[a-f0-9]{64}\.json", path.name):
        raise ValueError("导出任务路径无效")
    with ExitStack() as stack:
        try:
            stack.enter_context(process_lock(path.with_suffix(".run.lock")))
        except PipelineBusy:
            return
        job = json.loads(path.read_text(encoding="utf-8"))
        if job["state"] in exports.TERMINAL:
            return
        for slot in range(int(job["max_active"])):
            try:
                stack.enter_context(process_lock(path.parent / (".worker-slot-" + str(slot) + ".lock")))
                break
            except PipelineBusy:
                continue
        else:
            job.update(state="failed", error="导出进程槽位已满；不会自动重跑", finished_at=exports._now())
            atomic_json(path, job)
            return
        _execute(path, job, runner or exports.generate)


def _execute(path, job, runner):
    done = threading.Event()
    write_lock = threading.Lock()
    job.update(state="running", pid=os.getpid(), started_at=exports._now(),
               deadline_epoch=time.time() + job["timeout_seconds"])
    atomic_json(path, job)

    def watchdog():
        if done.wait(job["timeout_seconds"]):
            return
        with write_lock:
            if done.is_set():
                return
            job.update(state="timed_out", error="超过导出任务配置时限，已终止；不会自动重跑", finished_at=exports._now())
            atomic_json(path, job)
            os._exit(124)

    threading.Thread(target=watchdog, daemon=True).start()
    try:
        result = runner(job["params"], job["run_id"])
        state, error = "succeeded", None
    except Exception as exc:
        result, state, error = None, "failed", type(exc).__name__ + ": " + str(exc)[:400]
    with write_lock:
        done.set()
        job.update(state=state, finished_at=exports._now())
        if result is not None:
            job["result"] = result
        if error:
            job["error"] = error
        atomic_json(path, job)


if __name__ == "__main__":
    execute(sys.argv[1])
