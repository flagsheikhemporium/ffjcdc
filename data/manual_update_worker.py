# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""Manual updates use the same steps, locks and result semantics as daily updates."""
import sys
import traceback
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
LOGS = BASE / "logs"

from data.pipeline_runtime import (PipelineBusy, atomic_json, data_freshness,
                                   normalize_result, pipeline_summary, process_lock,
                                   step_result)


def run(ts):
    import os
    import data.daily_pipeline as dp

    LOGS.mkdir(parents=True, exist_ok=True)
    state = {"status": "running", "ts": ts, "pid": os.getpid(),
             "started_at": datetime.now().isoformat(timespec="seconds")}
    log_path = LOGS / f"manual_update_{ts}.log"
    state["log"] = log_path.name
    steps = []
    try:
        with process_lock(BASE / "data/logs/daily_pipeline.lock"):
            atomic_json(LOGS / f"manual_update_{ts}.json", state)
            with open(log_path, "w", encoding="utf-8") as handle, redirect_stdout(handle), redirect_stderr(handle):
                try:
                    dp.execute_pipeline(SimpleNamespace(minute_dir=dp.resolve_minute_dir(), skip_scan=False), steps)
                    archive = dp.run_step("时间戳文件归档", [dp.PY, "-X", "utf8", str(BASE / "data/logs_archive.py")], timeout=300)
                    steps.append(normalize_result("时间戳文件归档", archive))
                    freshness = data_freshness(dp.CACHE_DIR / "bars.db")
                    if not freshness["ok"]:
                        steps.append(step_result("行情新鲜度", "failed", freshness["reason"]))
                    state.update(pipeline_summary(steps, freshness))
                except Exception as exc:
                    traceback.print_exc()
                    state.update(status="failed", error=str(exc)[:300], steps=steps,
                                 failed_steps=[step["name"] for step in steps if step["status"] == "failed"])
    except PipelineBusy as exc:
        state.update(status="skipped", reason=str(exc), steps=[], failed_steps=[], skipped_steps=["手动更新"])
    except Exception as exc:
        state.update(status="failed", error=str(exc)[:300], steps=steps, failed_steps=["启动或锁失败"])
    finally:
        state["finished_at"] = datetime.now().isoformat(timespec="seconds")
        atomic_json(LOGS / f"manual_update_{ts}_done.json", state)
    return state


if __name__ == "__main__":
    result = run(sys.argv[1] if len(sys.argv) > 1 else datetime.now().strftime("%Y%m%d_%H%M%S_%f"))
    raise SystemExit(0 if result["status"] in {"done", "skipped"} else 1)
