# free signals: https://194-242-56-10.sslip.io/m/gh
"""No subprocess runs or real cache reads are permitted in these update tests."""
import json
import subprocess
from types import SimpleNamespace

from data import daily_pipeline as daily
from data import manual_update_worker as worker
from data.pipeline_runtime import step_result


def test_run_step_nonzero_and_timeout_are_failures(tmp_path, monkeypatch):
    monkeypatch.setattr(daily, "BASE", tmp_path)
    def failed(*args, **kwargs):
        kwargs['stderr'].write('synthetic failure')
        return SimpleNamespace(returncode=7)
    monkeypatch.setattr(daily, "run_bounded", failed)
    result = daily.run_step("broken", ["synthetic"])
    assert not result and result["returncode"] == 7
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("synthetic", 1)
    monkeypatch.setattr(daily, "run_bounded", timeout)
    assert daily.run_step("timeout", ["synthetic"], 1)["status"] == "failed"


def test_run_step_keeps_full_streams_and_exposes_structured_causes(tmp_path, monkeypatch):
    monkeypatch.setattr(daily, 'BASE', tmp_path)
    content = 'first evidence\n' + json.dumps({'errors': ['policy_fetch: synthetic timeout']}, indent=2)
    def failed(*args, **kwargs):
        kwargs['stdout'].write(content)
        kwargs['stderr'].write('secondary warning\n')
        return SimpleNamespace(returncode=1)
    monkeypatch.setattr(daily, 'run_bounded', failed)
    result = daily.run_step('compound', ['synthetic'])
    assert result['reason'] == 'policy_fetch: synthetic timeout'
    assert (tmp_path / result['stdout_log']).read_text() == content
    assert (tmp_path / result['stderr_log']).read_text() == 'secondary warning\n'


def test_manual_update_propagates_failed_steps_and_real_data_date(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "BASE", tmp_path)
    monkeypatch.setattr(worker, "LOGS", tmp_path / "logs")
    monkeypatch.setattr(daily, "resolve_minute_dir", lambda: "")
    monkeypatch.setattr(daily, "execute_pipeline", lambda args, steps: steps.append(step_result("scan", "failed", "synthetic exit=1")))
    monkeypatch.setattr(daily, "run_step", lambda *a, **k: False)
    monkeypatch.setattr(worker, "data_freshness", lambda *a: {"ok": False, "data_date": "2026-03-10", "reason": "stale"})
    result = worker.run("synthetic")
    assert result["status"] == "done_with_issues"
    assert result["failed_steps"] == ["scan", "时间戳文件归档", "行情新鲜度"]
    assert result["data_date"] == "2026-03-10"
    assert not (tmp_path / "data/logs/daily_pipeline.lock").exists()
    assert json.loads((tmp_path / "logs/manual_update_synthetic_done.json").read_text())["status"] != "done"


def test_daily_exception_releases_shared_lock_and_returns_nonzero(tmp_path, monkeypatch):
    monkeypatch.setattr(daily, "BASE", tmp_path)
    class Weekday:
        @staticmethod
        def now():
            from datetime import datetime
            return datetime(2026, 11, 2, 18)
    monkeypatch.setattr(daily, "datetime", Weekday)
    def broken(*args):
        raise RuntimeError("synthetic pipeline failure")
    monkeypatch.setattr(daily, "execute_pipeline", broken)
    assert daily.main([]) == 1
    assert not (tmp_path / "data/logs/daily_pipeline.lock").exists()
    state = json.loads(next((tmp_path / "logs").glob("daily_pipeline_*.json")).read_text())
    assert state["status"] == "failed"


def test_shared_pipeline_calculates_timing_before_card_consumers(tmp_path, monkeypatch):
    monkeypatch.setattr(daily, "BASE", tmp_path)
    monkeypatch.setattr(daily, "minute_download_root", lambda: tmp_path / "minutes")
    monkeypatch.setattr(daily, "health_check", lambda: True)
    import strategy.portfolio as portfolio
    monkeypatch.setattr(portfolio, "_load", lambda: {"positions": []})
    (tmp_path / "report").mkdir()
    (tmp_path / "report/daily_signal.py").touch()
    commands = []
    def run(name, command, timeout=0):
        commands.append((name, command))
        return True
    monkeypatch.setattr(daily, "run_step", run)
    steps = []
    daily.execute_pipeline(SimpleNamespace(minute_dir="", skip_scan=False), steps)
    names = [name for name, _ in commands]
    timing = names.index("新择时系统（适合买入判断）")
    assert timing < names.index("机会扫描 --pitch") < names.index("三层池（观察/候选/决策）")
    assert timing < names.index("今日信号（择时/审计）")
    source = next(command for name, command in commands if name == "日线增量")
    assert str(tmp_path / "data/daily_sources.py") in source
    assert "--allow-pipeline-lock" in source


def test_scheduler_shares_daily_lock_and_releases_own_lock(tmp_path, monkeypatch):
    from data.factorpool.core import scheduler
    from data.pipeline_runtime import process_lock
    monkeypatch.setattr(scheduler, "BASE", tmp_path)
    monkeypatch.setattr(scheduler, "_run", lambda *a, **k: {"errors": [], "executed": True})
    with process_lock(tmp_path / "data/logs/daily_pipeline.lock"):
        assert scheduler.run("daily")["skipped"]
        assert scheduler.run("daily", allow_pipeline_lock=True)["executed"]
    assert not (tmp_path / "data/logs/factor_scheduler.lock").exists()
    assert scheduler.run("daily")["executed"]
    assert not (tmp_path / "data/logs/daily_pipeline.lock").exists()
