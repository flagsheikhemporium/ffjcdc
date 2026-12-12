# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""信号与审批投影的风险边界；所有产物隔离到临时目录。"""
import json

import pytest


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -0.1, 1.1, "broken", True])
def test_invalid_cash_never_turns_into_full_position(tmp_path, monkeypatch, value):
    from report import daily_signal as signal
    from risk import data_audit
    monkeypatch.setattr(signal, "BASE", tmp_path)
    monkeypatch.setattr(signal, "OUT_DIR", tmp_path / "output")
    monkeypatch.setattr(data_audit.DataAuditor, "gate", lambda self: (True, {}))
    monkeypatch.setattr(data_audit.DataAuditor, "save_report", lambda *args: None)
    monkeypatch.setattr(signal, "v3_portfolio", lambda date: {"regime_cash_ratio": value, "codes": ["600001.SH"]})
    monkeypatch.setattr(signal, "_regime_label", lambda date: "")
    result = signal.generate("2026-11-02")
    assert result["regime_level"] == "exit"
    assert result["regime_cash_ratio"] == 1
    assert result["codes"] == result["buy_order"] == result["hold_plan"] == []
    assert "组合数据无效" in result["note"]


@pytest.mark.parametrize("action", ["undo", "drop"])
def test_human_pool_does_not_replay_a_cancelled_buy(tmp_path, monkeypatch, action):
    from factors.opportunities import pitch_track
    (tmp_path / "logs").mkdir()
    events = [{"decision_id": "buy-1", "code": "600001.SH", "action": "buy"},
              {"decision_id": "cancel-1", "code": "600001.SH", "action": action}]
    (tmp_path / "logs/deck_decisions.json").write_text(json.dumps(events))
    monkeypatch.setattr(pitch_track, "BASE", tmp_path)
    monkeypatch.setattr(pitch_track, "BARS_DB", tmp_path / "not_created.db")
    monkeypatch.setattr(pitch_track, "load_latest", lambda: {"entries": [
        {"code": "600001.SH", "pool_type": "human_select", "pool_type_before_decision": "auto_pitch",
         "decided": "buy", "decision_id": "buy-1"}]})
    result = pitch_track.append_human_select()
    assert result["entries"][0]["decided"] == ("" if action == "undo" else "drop")
    assert result["entries"][0]["pool_type"] == "auto_pitch"
    assert "decision_id" not in result["entries"][0]
    assert not (tmp_path / "not_created.db").exists()
