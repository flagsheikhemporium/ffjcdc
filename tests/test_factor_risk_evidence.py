"""Strong-factor eligibility requires current measured evidence, never seed mtime."""
import copy
import csv
import json
import os
from datetime import datetime

import pytest

from data.config import load_config
from factors.risk import factor_risk as risk


@pytest.fixture
def cfg():
    return load_config("factor_risk")


def _write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    return path


@pytest.fixture
def row():
    return {"factor": "synthetic_a", "status": "active", "icir120": 1.2, "t120": 6,
            "ic_win_rate": .7, "crowding": 50, "n_days": 365, "last_date": "2026-11-02"}


def _setup(tmp_path, monkeypatch, cfg, rows):
    monkeypatch.setattr(risk, "BASE", tmp_path)
    monkeypatch.setattr(risk, "_config", lambda: copy.deepcopy(cfg))
    monkeypatch.setattr(risk, "_freshness", lambda *a: {
        "ok": True, "expected_date": "2026-11-02", "data_date": "2026-11-02"})
    monkeypatch.setattr(risk, "_registry_names", lambda: {row["factor"] for row in rows})
    health = _write(tmp_path / cfg["health_directory"] / "health_20261102.csv", rows)
    manifest = tmp_path / cfg["manifest_directory"] / "factor_manifest_20261102.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"factors": [{"code": row["factor"], "category": "kline"} for row in rows]}))
    return health, manifest


def _build():
    path = risk.build(now=datetime(2026, 11, 2, 18))
    return json.loads(path.read_text())


def test_canonical_date_then_mtime_beats_seed_and_old_larger_file(tmp_path, monkeypatch, cfg, row):
    health, _ = _setup(tmp_path, monkeypatch, cfg, [row])
    folder = health.parent
    seed = _write(folder / "health_seed_20261103.csv", [dict(row, factor=f"seed_{i}") for i in range(10)])
    old = _write(folder / "health_20261101.csv", [dict(row, factor=f"old_{i}") for i in range(20)])
    os.utime(seed, ns=(999999999999999999, 999999999999999999))
    os.utime(old, ns=(999999999999999999, 999999999999999999))
    selected = risk.load_health_snapshot()
    assert selected["source"] == str(health) and selected["rows"][0]["factor"] == "synthetic_a"


def test_missing_canonical_and_corrupt_latest_never_fall_back_to_seed(tmp_path, monkeypatch, cfg, row):
    health, _ = _setup(tmp_path, monkeypatch, cfg, [row])
    _write(health.with_name("health_seed_20261103.csv"), [row])
    health.unlink()
    assert risk.load_health_snapshot()["error"]
    assert _build()["evidence_status"] == "insufficient"
    health.write_text("not_a_factor_column\ninvalid\n")
    assert risk.load_health_snapshot()["rows"] == []
    assert _build()["strong"] == []


def test_active_alias_keeps_original_thresholds_and_family_dedup(tmp_path, monkeypatch, cfg, row):
    cfg["families"] = {"same_family": ["synthetic_a", "synthetic_b"]}
    second = dict(row, factor="synthetic_b", status="有效", icir120=.9)
    _setup(tmp_path, monkeypatch, cfg, [row, second])
    result = _build()
    assert result["evidence_status"] == "ok"
    assert result["n_strong_nominal"] == 2 and result["n_strong_independent"] == 1
    assert result["strong"][0]["factor"] == "synthetic_a"
    assert result["thresholds"] == {"minimum_icir": .5, "minimum_t": 4, "minimum_win_rate": .6,
                                     "maximum_crowding": 90.0, "minimum_n_days": 250}


@pytest.mark.parametrize("field,value", [("icir120", .499), ("t120", 3.999), ("ic_win_rate", .599),
                                         ("crowding", 90), ("n_days", 249)])
def test_each_original_gate_still_rejects(tmp_path, monkeypatch, cfg, row, field, value):
    row[field] = value
    _setup(tmp_path, monkeypatch, cfg, [row])
    result = _build()
    assert result["evidence_status"] == "ok" and result["strong"] == []


def test_threshold_boundary_and_banned_or_low_frequency_rules(tmp_path, monkeypatch, cfg, row):
    row.update(icir120=.5, t120=4, ic_win_rate=.6, crowding=89.999, n_days=250)
    _, manifest = _setup(tmp_path, monkeypatch, cfg, [row])
    assert _build()["n_strong_independent"] == 1
    cfg["express_banned"].append("synthetic_a")
    assert _build()["strong"] == []
    cfg["express_banned"].remove("synthetic_a")
    manifest.write_text(json.dumps({"factors": [{"code": "synthetic_a", "category": "fundamental_lowfreq"}]}))
    assert _build()["strong"] == []


@pytest.mark.parametrize("field,value", [("last_date", ""), ("last_date", "2026-09-01"),
                                         ("ic_win_rate", ""), ("crowding", "nan"), ("n_days", "")])
def test_missing_or_stale_metrics_do_not_inherit_historical_permission(tmp_path, monkeypatch, cfg, row, field, value):
    row[field] = value
    cfg["historical_parameters"]["table"]["synthetic_a"] = {
        "n_days": 365, "win_rate": .9, "crowd_proxy": 20, "style_exposed": "false"}
    _setup(tmp_path, monkeypatch, cfg, [row])
    result = _build()
    assert result["evidence_status"] == "insufficient" and result["strong"] == []


def test_current_small_partial_health_is_not_replaced_by_old_full_evidence(tmp_path, monkeypatch, cfg, row):
    _setup(tmp_path, monkeypatch, cfg, [row])
    monkeypatch.setattr(risk, "_registry_names", lambda: {"synthetic_a", "missing_b"})
    result = _build()
    assert result["registry_coverage"] == .5 and result["strong"] == []
    assert "注册表比例" in " ".join(result["evidence_reasons"])


def test_latest_blocks_stale_market_and_changed_source_hash(tmp_path, monkeypatch, cfg, row):
    health, _ = _setup(tmp_path, monkeypatch, cfg, [row])
    _build()
    assert risk.latest()["n_strong_independent"] == 1
    health.write_text(health.read_text().replace("1.2", "0.9"))
    assert risk.latest()["express_blocked"] and risk.latest()["strong"] == []
    _build()
    monkeypatch.setattr(risk, "_freshness", lambda *a: {
        "ok": True, "expected_date": "2026-11-03", "data_date": "2026-11-03"})
    assert risk.latest()["strong"] == []


def test_legacy_imports_read_configuration_dynamically(monkeypatch):
    from factors.risk import strong_factor_table
    import data.config as shared
    first = strong_factor_table.EXPRESS_BANNED
    assert first == {"lhb_jg_cnt_20", "limup_ex_5"}
    import factors.risk.strong_factor_table as legacy
    cfg = load_config("factor_risk")
    cfg["express_banned"] = ["new_synthetic"]
    monkeypatch.setattr(legacy, "load_config", lambda *a, **k: cfg)
    assert legacy.EXPRESS_BANNED == {"new_synthetic"}


def test_consistency_zero_alpha_warn_does_not_remove_st_failure(monkeypatch):
    from data import check_consistency as consistency
    from factors.opportunities import scan
    from strategy import portfolio
    monkeypatch.setattr(consistency, "_latest", lambda *a: {})
    monkeypatch.setattr(consistency, "_api", lambda *a: {})
    monkeypatch.setattr(consistency.glob, "glob", lambda pattern: ["synthetic.csv"] if "daily_scores" in pattern else [])
    monkeypatch.setattr(scan, "load_strong_hits", lambda: {})
    monkeypatch.setattr(portfolio, "_load", lambda: {"positions": []})
    class Connection:
        def execute(self, sql, *args):
            if "MAX(date)" in sql:
                value = "2026-11-02"
            else:
                value = 2 if "is_st=1" in sql else 2000
            return type("Cursor", (), {"fetchone": lambda self: (value,)})()
        def close(self):
            pass
    import sqlite3
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: Connection())
    report = consistency.check(return_report=True)
    checks = {row["name"]: row for row in report["checks"]}
    assert checks["强因子直通"]["status"] == "WARN"
    assert checks["is_st 覆盖率"]["status"] == "FAIL"
    assert "最低 50" in checks["is_st 覆盖率"]["detail"]
    assert report["status"] == "failed"
