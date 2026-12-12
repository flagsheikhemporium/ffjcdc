# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Pipeline verification collects all evidence using synthetic files and calls."""
import copy
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from data import verify_day_pipeline as verify
from data.config import load_config


@pytest.fixture
def config():
    return load_config("pipeline_verification")


def test_panel_uses_configured_columns_and_full_population(config, monkeypatch, tmp_path):
    config["daily_panel"].update(required_factors=["configured"], minimum_available_columns=1,
                                 minimum_nonnull_fraction=.5)
    frame = pd.DataFrame({"configured_rank": [None] * 3000 + [.9] * 3001, "date": "2026-11-02"})
    monkeypatch.setattr(verify, "_daily", lambda cfg: (tmp_path / "daily.csv", frame, {"source": "synthetic"}))
    monkeypatch.setattr(verify, "_registry", lambda: {"configured": {"status": "active", "score": 70}})
    result = verify._panel_check(config, "2026-11-02")
    assert result["status"] == "PASS"
    assert result["evidence"]["columns"]["configured_rank"]["registered"]
    frame.loc[3000:, "configured_rank"] = None
    assert verify._panel_check(config, "2026-11-02")["status"] == "FAIL"


def test_old_future_or_unregistered_panels_never_pass(config, monkeypatch, tmp_path):
    config["daily_panel"].update(required_factors=["configured"], minimum_available_columns=1)
    frame = pd.DataFrame({"configured_rank": [.9], "date": ["2026-11-02"]})
    monkeypatch.setattr(verify, "_daily", lambda cfg: (tmp_path / "daily.csv", frame, {}))
    monkeypatch.setattr(verify, "_registry", lambda: {"configured": {"status": "active"}})
    for day in (None, "2026-11-01", "2026-11-03"):
        assert verify._panel_check(config, day)["status"] == "FAIL"
    monkeypatch.setattr(verify, "_registry", lambda: {})
    assert verify._panel_check(config, "2026-11-02")["status"] == "FAIL"


@pytest.mark.parametrize("bad_date", [None, "bad", "2026-11-03"])
def test_every_panel_row_requires_the_expected_date(config, monkeypatch, tmp_path, bad_date):
    config["daily_panel"].update(required_factors=["configured"], minimum_available_columns=1)
    frame = pd.DataFrame({"configured_rank": [.9,.8], "date": ["2026-11-02", bad_date]})
    monkeypatch.setattr(verify, "_daily", lambda cfg: (tmp_path/'daily.csv', frame, {}))
    monkeypatch.setattr(verify, "_registry", lambda: {"configured": {"status":"active"}})
    assert verify._panel_check(config, "2026-11-02")["status"] == "FAIL"


def test_fresh_complete_evidence_with_zero_alpha_is_warning(config, tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "BASE", tmp_path)
    output = tmp_path / "output"
    output.mkdir()
    health = tmp_path / config["artifacts"]["health_directory"] / "health_20261102.csv"
    health.parent.mkdir(parents=True)
    health.write_text("factor,last_date\nsynthetic,2026-11-02\n")
    payload = {"ts": "2026-11-02 18:00:00", "source_health": str(health), "evidence_status": "ok",
               "n_strong_independent": 0, "n_strong_nominal": 0,
               "archive": [{"factor": "synthetic", "last_date": "2026-11-02"}]}
    path = output / "factor_risk_20261102.json"
    path.write_text(json.dumps(payload))
    assert verify._strong_check(config, "2026-11-02")["status"] == "WARN"
    payload["archive"][0]["last_date"] = ""
    path.write_text(json.dumps(payload))
    assert verify._strong_check(config, "2026-11-02")["status"] == "FAIL"


def test_seed_source_and_old_generation_are_not_fresh_evidence(config, tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "BASE", tmp_path)
    (tmp_path / "output").mkdir()
    health = tmp_path / config["artifacts"]["health_directory"] / "health_20261102.csv"
    health.parent.mkdir(parents=True)
    health.touch()
    (tmp_path / "output/factor_risk_20261102.json").write_text(json.dumps({
        "ts": "2026-09-14", "source_health": str(health.with_name("health_seed_20260906.csv")),
        "archive": [{"last_date": "2026-11-02"}]}))
    result = verify._strong_check(config, "2026-11-02")
    assert result["status"] == "FAIL" and "过期" in result["reason"] and "当前health" in result["reason"]


def test_chain_does_not_exempt_supplier_keywords(config, monkeypatch):
    config["chain"].update(minimum_nodes=1, required_nodes=["实盘裁决"])
    monkeypatch.setattr(verify, "_api", lambda *a: {"ok": True, "chain": [
        {"name": "实盘裁决", "ok": False, "note": "供应商 内容滞后 外包未接入"}]})
    result = verify._chain(config)
    assert result["status"] == "FAIL" and len(result["evidence"]["bad_nodes"]) == 1


def test_configured_optional_minute_module_is_explicit_warning(config, monkeypatch):
    config['chain'].update(minimum_nodes=2, required_nodes=['实盘裁决'], optional_nodes=['分钟数据'])
    nodes = [{'name': '实盘裁决', 'ok': True}, {'name': '分钟数据', 'ok': False, 'note': '未接入'}]
    monkeypatch.setattr(verify, '_api', lambda *a: {'ok': False, 'chain': nodes})
    result = verify._chain(config)
    assert result['status'] == 'WARN' and result['evidence']['optional_unavailable'] == [nodes[1]]
    nodes[0]['ok'] = False
    assert verify._chain(config)['status'] == 'FAIL'


def test_consistency_preserves_nonzero_stdout_stderr(config, monkeypatch):
    monkeypatch.setattr(verify.subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=1, stdout="ST coverage 2 < 50", stderr="synthetic stderr"))
    result = verify._consistency(config)
    assert result["status"] == "FAIL"
    assert result["evidence"] == {"returncode": 1, "stdout": "ST coverage 2 < 50", "stderr": "synthetic stderr"}


def test_consistency_zero_exit_requires_structured_success(config, monkeypatch):
    monkeypatch.setattr(verify.subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=0, stdout="unexpected empty output", stderr=""))
    assert verify._consistency(config)["status"] == "FAIL"
    monkeypatch.setattr(verify.subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=0, stdout=json.dumps({"status": "success", "checks": []}), stderr=""))
    assert verify._consistency(config)["status"] == "PASS"


def _setup_run(tmp_path, monkeypatch, config):
    monkeypatch.setattr(verify, "BASE", tmp_path)
    monkeypatch.setattr(verify, "load_config", lambda *a, **k: copy.deepcopy(config))
    monkeypatch.setattr(verify, "data_freshness", lambda *a: {
        "ok": False, "reason": "coverage below threshold", "data_date": "2026-11-02", "expected_date": "2026-11-02"})
    for name in ("_panel_check", "_artifact_check", "_strong_check", "_consistency", "_live_validation", "_chain"):
        monkeypatch.setattr(verify, name, lambda *a: verify._result("PASS", "synthetic"))
    import factors.opportunities.scan as scan
    import factors.opportunities.shortterm_hook as shortterm
    monkeypatch.setattr(scan, "load_external_signals", lambda: {})
    monkeypatch.setattr(shortterm, "load_shortterm", lambda: {})
    monkeypatch.setattr(verify, "_registry", lambda: {})
    monkeypatch.setattr(verify, "_daily", lambda *a: (tmp_path / "daily.csv", pd.DataFrame(), {"source": "synthetic"}))
    return verify


def test_all_twelve_checks_survive_exceptions_and_preserve_coverage_failure(tmp_path, monkeypatch, config):
    _setup_run(tmp_path, monkeypatch, config)
    def broken(*args):
        raise ValueError("synthetic corrupt panel")
    monkeypatch.setattr(verify, "_panel_check", broken)
    result = verify.run()
    assert result["n_checks"] == 12 and result["status"] == "failed"
    assert result["checks"][0]["status"] == "FAIL"
    assert result["checks"][1]["evidence"]["message"] == "synthetic corrupt panel"
    assert result["checks"][-1]["status"] == "PASS"
    persisted = json.loads(Path(result["artifact"]).read_text())
    assert persisted["checks"][0]["evidence"]["freshness"]["ok"] is False


def test_timeout_captures_partial_evidence_and_returns_nonzero(tmp_path, monkeypatch, config):
    _setup_run(tmp_path, monkeypatch, config)
    def timeout(*args):
        raise subprocess.TimeoutExpired("synthetic", 2, output=b"partial result", stderr=b"timeout evidence")
    monkeypatch.setattr(verify, "_consistency", timeout)
    assert verify.main() == 1
    path = next((tmp_path / "output").glob("pipeline_verification_*.json"))
    result = json.loads(path.read_text())
    evidence = result["checks"][9]["evidence"]
    assert evidence["stdout"] == "partial result" and evidence["stderr"] == "timeout evidence"


def test_no_cache_constructor_or_factor_build_in_verifier():
    source = Path(verify.__file__).read_text()
    assert "DailyCache(" not in source and "factor_risk.build(" not in source
