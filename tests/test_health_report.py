# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Health summaries use synthetic artifacts and never run the real scanner."""
import json
import os
import shutil
from datetime import datetime
from pathlib import Path

import pytest

from data.health_report import health_summary

NOW = datetime(2026, 11, 3, 12)


@pytest.fixture
def root(tmp_path):
    (tmp_path / "report").mkdir()
    (tmp_path / "config").mkdir()
    template = Path(__file__).resolve().parents[1] / "config/health_scan.yaml.example"
    shutil.copy(template, tmp_path / "config/health_scan.yaml.example")
    return tmp_path


def report(root, *, ts="2026-11-03 11:00:00", all_ok=False, name="health_scan_latest.json", **extra):
    data = {"ts": ts, "all_ok": all_ok, "bad": [] if all_ok else ["API /api/winrates → 404"],
            "pages": {"n": 31, "ok": 31}, "apis": {"n": 31, "ok": 31}, "consistency": all_ok}
    data.update(extra)
    path = root / "report" / name
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def test_recent_failure_keeps_error_and_timestamp(root):
    report(root)
    summary = health_summary(root, now=NOW)
    assert summary["status"] == "failed" and summary["level"] == "high"
    assert summary["stale"] is False and summary["all_ok"] is False
    assert "2026-11-03 11:00:00" in summary["msg"] and "/api/winrates" in summary["msg"]
    assert summary["alerts"][0]["msg"] == summary["msg"]


@pytest.mark.parametrize("all_ok", [False, True])
def test_expired_scan_is_not_presented_as_current_health(root, all_ok):
    report(root, ts="2026-09-14 08:37:55", all_ok=all_ok)
    summary = health_summary(root, now=NOW)
    assert summary["status"] == "stale" and summary["level"] == "mid"
    assert summary["all_ok"] is all_ok and summary["stale"] is True
    assert "已过期" in summary["msg"] and "2026-09-14 08:37:55" in summary["msg"]
    if not all_ok:
        assert "历史扫描失败" in summary["msg"] and "/api/winrates" in summary["msg"]


def test_recent_success_keeps_scan_counts_and_needs_no_alert(root):
    report(root, all_ok=True)
    summary = health_summary(root, now=NOW)
    assert summary["status"] == "ok" and summary["level"] == "ok"
    assert "31/31 页" in summary["msg"] and summary["alerts"] == []


def test_missing_or_damaged_report_never_claims_health(root):
    assert health_summary(root, now=NOW)["status"] == "missing"
    path = root / "report/health_scan_latest.json"
    for content in ("{", "[]", '{"all_ok": "true"}', '{"all_ok": true, "ts": "broken"}'):
        path.write_text(content)
        summary = health_summary(root, now=NOW)
        assert summary["status"] == "invalid" and summary["all_ok"] is None
        assert summary["level"] == "mid" and summary["alerts"]


def test_report_timestamp_controls_age_and_selection_even_after_copy(root):
    old = report(root, ts="2026-09-14 08:37:55", name="health_scan_latest.json")
    recent = report(root, all_ok=True, name="health_scan_20261103_110000.json")
    os.utime(old, (NOW.timestamp(), NOW.timestamp()))
    os.utime(recent, (datetime(2026, 9, 1).timestamp(),) * 2)
    summary = health_summary(root, now=NOW)
    assert summary["status"] == "ok" and summary["age_hours"] == 1
    assert summary["report"].endswith(recent.name)


def test_missing_timestamp_uses_mtime_but_invalid_timestamp_does_not(root):
    path = report(root, ts=None, all_ok=True)
    os.utime(path, (datetime(2026, 11, 3, 10).timestamp(),) * 2)
    summary = health_summary(root, now=NOW)
    assert summary["age_hours"] == 2 and summary["status"] == "ok"
    report(root, ts="invalid", all_ok=True)
    assert health_summary(root, now=NOW)["status"] == "invalid"


def test_freshness_configuration_is_read_on_each_call(root):
    report(root, all_ok=True)
    local = root / "config/health_scan.yaml"
    local.write_text("freshness: {max_age_hours: 0.5}\n")
    assert health_summary(root, now=NOW)["status"] == "stale"
    local.write_text("freshness: {max_age_hours: 2}\n")
    assert health_summary(root, now=NOW)["status"] == "ok"
    local.write_text("freshness: {max_age_hours: false}\n")
    assert health_summary(root, now=NOW)["status"] == "invalid"


def test_damaged_archive_is_visible_without_hiding_a_valid_scan(root):
    report(root, all_ok=True)
    (root / "report/health_scan_archive.json").write_text("{")
    summary = health_summary(root, now=NOW)
    assert summary["status"] == "ok" and summary["errors"]
    assert summary["alerts"][0]["level"] == "mid"


def test_brief_and_alerts_share_the_health_summary(root, monkeypatch):
    from data import calendar_hook, health_report
    from deck import live_api

    expected = {"level": "mid", "msg": "健康扫描已过期（2026-09-14 08:37:55）；历史扫描失败：API 404",
                "ts": "2026-09-14 08:37:55", "stale": True}
    calls = []

    def summary(*, base):
        calls.append(base)
        return dict(expected, alerts=[{"cat": "系统", "level": expected["level"], "msg": expected["msg"]}])

    monkeypatch.setattr(health_report, "health_summary", summary)
    monkeypatch.setattr(live_api, "BASE", root)
    monkeypatch.setattr(live_api.glob, "glob", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(live_api, "live_validation", lambda: {})
    monkeypatch.setattr(live_api, "live_chain", lambda: {})
    monkeypatch.setattr(live_api, "live_strong_hits", lambda: {})
    monkeypatch.setattr(live_api, "_bars_version", lambda: "synthetic")
    monkeypatch.setattr(live_api, "_alrt_cache", {"ts": 0, "data": None})
    monkeypatch.setattr(calendar_hook, "get_window", lambda: None)
    monkeypatch.setattr(calendar_hook, "upcoming", lambda **_kwargs: [])

    item = next(item for item in live_api.live_brief()["items"] if item["cat"] == "系统健康")
    assert item == {"cat": "系统健康", "level": expected["level"], "msg": expected["msg"],
                    "scan_ts": expected["ts"], "stale": True}
    alerts = live_api.live_alerts()["alerts"]
    assert {"cat": "系统", "level": expected["level"], "msg": expected["msg"]} in alerts
    assert calls == [root, root]
