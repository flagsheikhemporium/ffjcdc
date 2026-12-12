# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Synthetic factor-pool regressions; no real prices, policy fetch, or evaluation."""
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from factors.pool import lifecycle, settings
from factors.pool.registry import FactorRegistry


@pytest.fixture
def cfg():
    return {"enabled": True, "thresholds": {"active": 65, "candidate": 40},
            "fetch_on_sched": True, "evaluate_on_sched": True,
            "daily_eval_limit": 1, "daily_eval_sample_limit": 500,
            "evaluation_timeout_seconds": 7, "diagnostic_tail_chars": 1500,
            "evaluation_period": {"start": "2020-01-01", "end": "2025-12-31"},
            "ts_eval_start": "2015-01"}


@pytest.fixture
def reg(tmp_path):
    registry = FactorRegistry(tmp_path / "synthetic_factors.db")
    registry.register("rps_120", family="动量")
    registry.update_score("rps_120", 71.2, status="active",
                          detail={"evaluation_status": "ok", "last_success_at": "2025-01-01 00:00:00"})
    return registry


def _process(monkeypatch, *, returncode=0, stdout="评分 99", stderr="", payload=None):
    def run(cmd, **kwargs):
        assert kwargs["cwd"] == str(lifecycle.BASE)
        assert kwargs["timeout"] == 7
        assert "evaluate_worker.py" in cmd[3]
        output = Path(cmd[cmd.index("--output-dir") + 1])
        if payload is not None:
            (output / "result.json").write_text(json.dumps(payload), encoding="utf-8")
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)
    monkeypatch.setattr(lifecycle.subprocess, "run", run)


def test_nonzero_with_score_line_does_not_promote_or_erase_score(reg, cfg, monkeypatch):
    monkeypatch.setattr(lifecycle, "load_pool_config", lambda: cfg)
    _process(monkeypatch, returncode=7, stderr="synthetic provider failure")
    result = lifecycle.evaluate_factor(reg, reg.get("rps_120"), sample_limit=500)
    assert result["evaluation_status"] == "failed"
    assert result["returncode"] == 7 and result["stderr_tail"] == "synthetic provider failure"
    assert result["last_success_at"] == "2025-01-01 00:00:00"
    assert reg.get("rps_120")["score"] == 71.2
    assert reg.get("rps_120")["status"] == "active"


@pytest.mark.parametrize("payload", [None, {"factor": "wrong", "evaluation_status": "ok", "score": 99},
                                      {"factor": "rps_120", "evaluation_status": "ok", "score": float("nan")}])
def test_missing_mismatched_nonfinite_results_are_failures(reg, cfg, monkeypatch, payload):
    monkeypatch.setattr(lifecycle, "load_pool_config", lambda: cfg)
    _process(monkeypatch, payload=payload)
    result = lifecycle.evaluate_factor(reg, reg.get("rps_120"))
    assert result["evaluation_status"] == "failed"
    assert reg.get("rps_120")["score"] == 71.2


def test_timeout_is_retained_and_visible(reg, cfg, monkeypatch):
    monkeypatch.setattr(lifecycle, "load_pool_config", lambda: cfg)
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("synthetic", 7, output=b"partial output", stderr=b"timeout detail")
    monkeypatch.setattr(lifecycle.subprocess, "run", timeout)
    result = lifecycle.evaluate_factor(reg, reg.get("rps_120"))
    assert result["evaluation_status"] == "failed" and result["timed_out"]
    assert result["stdout_tail"] == "partial output" and result["stderr_tail"] == "timeout detail"
    assert reg.get("rps_120")["score"] == 71.2


@pytest.mark.parametrize("score,status", [(65, "active"), (64.9, "candidate"), (40, "candidate"), (39.9, "retired")])
def test_success_keeps_existing_entry_thresholds(reg, cfg, monkeypatch, score, status):
    monkeypatch.setattr(lifecycle, "load_pool_config", lambda: cfg)
    _process(monkeypatch, payload={"factor": "rps_120", "evaluation_status": "ok", "score": score,
                                  "metrics": {"scorecard": {"score": score}}})
    result = lifecycle.evaluate_factor(reg, reg.get("rps_120"))
    assert result["evaluation_status"] == "ok" and result["score_parsed"] == score
    assert reg.get("rps_120")["status"] == status and reg.get("rps_120")["score"] == score


def test_zero_limit_and_locked_factors_do_not_execute(reg, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("evaluation must not execute")
    monkeypatch.setattr(lifecycle, "evaluate_factor", unexpected)
    assert lifecycle.evaluate_pool(reg, limit=0) == []
    reg.set_status("rps_120", "active", locked=True)
    assert lifecycle.evaluate_pool(reg, limit=1) == []
    with pytest.raises(ValueError):
        lifecycle.evaluate_pool(reg, limit=-1)


def test_pool_does_not_swallow_unexpected_evaluation_failure(reg, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("synthetic scheduler boundary")
    monkeypatch.setattr(lifecycle, "evaluate_factor", fail)
    results = lifecycle.evaluate_pool(reg, limit=1)
    assert len(results) == 1 and results[0]["evaluation_status"] == "failed"
    assert results[0]["error"] == "synthetic scheduler boundary"
    assert reg.get("rps_120")["score"] == 71.2


def _scheduler(tmp_path, monkeypatch, reg, cfg):
    from data.factorpool.core import scheduler
    monkeypatch.setattr(scheduler, "BASE", tmp_path)
    monkeypatch.setattr(scheduler, "OUT", tmp_path / "output")
    monkeypatch.setattr(scheduler, "FactorRegistry", lambda: reg)
    monkeypatch.setattr(scheduler, "load_pool_config", lambda: cfg)
    for fn in ("_write_manifest", "_write_health", "_write_daily_scores"):
        monkeypatch.setattr(scheduler, fn, lambda *args: tmp_path / "synthetic.json")
    monkeypatch.setattr(scheduler, "_write_ui", lambda *args: None)
    monkeypatch.setattr(scheduler, "_mark_unsupported", lambda *args: 0)
    monkeypatch.setattr(scheduler, "write_report", lambda *args: None)
    return scheduler


def test_policy_failure_keeps_scoring_success_and_archives_evidence(tmp_path, reg, cfg, monkeypatch):
    scheduler = _scheduler(tmp_path, monkeypatch, reg, cfg)
    def policy_fail():
        raise TimeoutError("synthetic FRED timeout")
    monkeypatch.setattr(scheduler, "fetch_policy_data", policy_fail)
    monkeypatch.setattr(scheduler, "evaluate_pool", lambda *a, **k: [
        {"factor": "rps_120", "evaluation_status": "ok"}])
    result = scheduler._run("daily")
    assert result["status"] == "partial"
    assert result["evaluated"] == 1 and result["evaluation_attempts"] == 1
    assert result["steps"]["policy_fetch"]["status"] == "failed"
    assert result["steps"]["evaluation"]["status"] == "success"
    assert result["errors"] == ["policy_fetch: synthetic FRED timeout"]
    archive = json.loads((tmp_path / result["files"]["evaluation_archive"]).read_text())
    assert archive["factors"]["rps_120"]["score"] == 71.2


def test_failed_attempt_not_counted_as_evaluated(tmp_path, reg, cfg, monkeypatch):
    scheduler = _scheduler(tmp_path, monkeypatch, reg, cfg)
    monkeypatch.setattr(scheduler, "evaluate_pool", lambda *a, **k: [
        {"factor": "rps_120", "evaluation_status": "failed", "error": "child failed", "returncode": 1}])
    result = scheduler._run("daily", skip_policy=True)
    assert result["evaluated"] == 0 and result["evaluation_attempts"] == 1
    assert result["steps"]["evaluation"]["status"] == "failed" and result["errors"]


def test_config_failure_returns_explicit_error_without_evaluation(tmp_path, reg, cfg, monkeypatch):
    scheduler = _scheduler(tmp_path, monkeypatch, reg, cfg)
    def malformed():
        raise ValueError("synthetic invalid config")
    monkeypatch.setattr(scheduler, "load_pool_config", malformed)
    monkeypatch.setattr(scheduler, "evaluate_pool", lambda *a, **k: pytest.fail("invalid config must not evaluate"))
    result = scheduler._run("daily")
    assert result["status"] == "partial" and result["errors"] == ["config: synthetic invalid config"]


def test_settings_preserve_legacy_values_without_erasing_template_fields(cfg, monkeypatch):
    monkeypatch.setattr(settings, "load_config", lambda *a, **k: cfg)
    monkeypatch.setattr(settings, "load_params", lambda: {"factor_pool": {"daily_eval_limit": 2, "ts_eval_start": None}})
    result = settings.load_pool_config()
    assert result["daily_eval_limit"] == 2 and result["evaluation_timeout_seconds"] == 7
    assert result["ts_eval_start"] == "2015-01"


def test_worker_isolates_batch_reports_without_changing_score(tmp_path, cfg, monkeypatch):
    from factors.pool import evaluate_worker
    from validation import factor_evaluator
    old_output = factor_evaluator.OUT_DIR
    old_start, old_end = factor_evaluator.START, factor_evaluator.END
    monkeypatch.setattr(evaluate_worker, "load_pool_config", lambda: cfg)
    def synthetic(*, limit, factor_names):
        assert limit == 500 and factor_names == ["rps_120"]
        assert factor_evaluator.OUT_DIR == tmp_path
        return {"rps_120": {"scorecard": {"score": 65.8}, "ic": {"icir": -0.459}}}
    monkeypatch.setattr(factor_evaluator, "evaluate_all", synthetic)
    try:
        result = evaluate_worker.evaluate("rps_120", tmp_path, 500)
        assert result["score"] == 65.8 and result["evaluation_period"] == cfg["evaluation_period"]
        assert json.loads((tmp_path / "result.json").read_text())["metrics"]["ic"]["icir"] == -0.459
    finally:
        factor_evaluator.OUT_DIR = old_output
        factor_evaluator.START, factor_evaluator.END = old_start, old_end


def test_missing_bar_database_does_not_report_today_as_data_date(tmp_path, monkeypatch):
    from data.factorpool.core import scheduler
    monkeypatch.setattr(scheduler, "BARS", tmp_path / "missing.db")
    assert scheduler._data_date() is None
