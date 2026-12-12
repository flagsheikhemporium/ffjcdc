# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""审批门控只使用临时产物；不访问行情源和真实数据库。"""
import io
import json
from pathlib import Path

import pytest

from risk import decision_gate as gate
from strategy.decision_cards import decision_cards
from deck import deck_server as server


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def context_files(tmp_path):
    write(tmp_path / "output/timing_system.json", {"date": "2026-11-02", "score": 60, "level": "适合买入"})
    write(tmp_path / "output/daily_signal.json", {"date": "2026-11-02", "regime_level": "full", "gate": {"ok": True}})
    from risk.stock_risk import risk_policy
    risk = {**risk_policy(), "code": "TEST.SH", "as_of": "2026-11-02", "status": "available",
            "source": "synthetic_verified_quality", "period": "2026-06-30", "ann_date": "2026-08-01"}
    write(tmp_path / "logs/pitch_v2.json", {"date": "2026-11-02", "pitch": [
        {"code": "TEST.SH", "otype": "revalue", "risk_level": "PASS", "risk_evidence": risk}]})
    return tmp_path


FRESH = {"ok": True, "data_date": "2026-11-02", "expected_date": "2026-11-02"}


def test_fresh_valid_candidate_can_be_approved(context_files):
    allowed, reason, _ = gate.check_buy("test.sh", base=context_files, freshness=FRESH)
    assert allowed and not reason
    assert not gate.check_buy("OUTSIDE.SH", base=context_files, freshness=FRESH)[0]


@pytest.mark.parametrize("score", [20, "20", None, "bad", float("nan"), True])
def test_missing_or_defensive_score_cannot_bypass_gate(context_files, score):
    write(context_files / "output/timing_system.json", {"date": "2026-11-02", "score": score, "level": "适合买入"})
    assert not gate.check_buy("TEST.SH", base=context_files, freshness=FRESH)[0]


@pytest.mark.parametrize("mutation", ["missing", "corrupt", "old", "forbidden", "audit", "regime", "candidate", "history"])
def test_unavailable_or_inconsistent_evidence_blocks_buy(context_files, mutation):
    timing = context_files / "output/timing_system.json"
    if mutation == "missing":
        timing.unlink()
    elif mutation == "corrupt":
        timing.write_text("{")
    elif mutation == "old":
        write(timing, {"date": "2026-10-30", "score": 60, "level": "适合买入"})
    elif mutation == "forbidden":
        write(timing, {"date": "2026-11-02", "score": 20, "level": "不适合买入"})
    elif mutation == "audit":
        write(context_files / "output/daily_signal.json", {"date": "2026-11-02", "regime_level": "full", "gate": []})
    elif mutation == "regime":
        write(context_files / "output/daily_signal.json", {"date": "2026-11-02", "regime_level": "exit", "gate": {"ok": True}})
    elif mutation == "candidate":
        write(context_files / "logs/pitch_v2.json", {"date": "2026-10-30", "pitch": [{"code": "TEST.SH"}]})
    else:
        (context_files / "logs/deck_decisions.json").write_text("{")
    assert not gate.check_buy("TEST.SH", base=context_files, freshness=FRESH)[0]


def test_recently_generated_files_do_not_make_old_bars_fresh(context_files):
    freshness = {**FRESH, "ok": False, "data_date": "2026-10-13", "reason": "行情滞后"}
    assert not gate.check_buy("TEST.SH", base=context_files, freshness=freshness)[0]


def test_request_timings_do_not_change_gate_semantics(context_files, monkeypatch):
    ticks = iter(n / 1000 for n in range(100))
    monkeypatch.setattr(gate, "perf_counter", lambda: next(ticks))
    context = gate.decision_context(base=context_files, freshness=FRESH)
    timing = context['performance']
    assert context['allow_buy'] and context['by_code']['TEST.SH']['allow_buy']
    assert timing['total_ms'] == 9
    assert len(timing['stages_ms']) == 8
    assert all(value == 1 for value in timing['stages_ms'].values())
    assert timing['candidate_count'] == len(context['candidates']) == 1
    blocked = gate.decision_context(base=context_files, freshness={**FRESH, 'ok': False})
    assert not blocked['allow_buy']
    assert blocked['performance']['stages_ms'] is not timing['stages_ms']


@pytest.mark.parametrize("mutation", ["block", "missing", "unknown", "stale", "model", "future_notice", "fake_notice", "wrong_symbol"])
def test_healthy_global_gate_never_bypasses_individual_risk(context_files, mutation):
    path = context_files / "logs/pitch_v2.json"
    payload = json.loads(path.read_text())
    card = payload["pitch"][0]
    if mutation == "block":
        card["risk_level"] = "BLOCK"
    elif mutation == "missing":
        card.pop("risk_evidence")
    elif mutation == "unknown":
        card["risk_level"] = "NO_DATA"
    elif mutation == "stale":
        card["risk_evidence"]["as_of"] = "2026-10-30"
    elif mutation == "model":
        card["risk_evidence"]["configuration_sha256"] = "old-model"
    elif mutation == "future_notice":
        card["risk_evidence"]["ann_date"] = "2026-11-03"
    elif mutation == "fake_notice":
        card["risk_evidence"]["ann_date"] = card["risk_evidence"]["period"]
    else:
        card["risk_evidence"]["code"] = "OTHER.SH"
    write(path, payload)
    allowed, reason, context = gate.check_buy("TEST.SH", base=context_files, freshness=FRESH)
    assert context["allow_buy"]  # all market-wide checks pass
    assert not allowed and reason
    assert context["by_code"]["TEST.SH"]["risk_level"] == card["risk_level"]


def test_undo_restores_pending_card_and_preserves_deduplication(context_files):
    write(context_files / "logs/deck_decisions.json", [
        {"code": "TEST.SH", "action": "buy"}, {"code": "TEST.SH", "action": "undo"},
    ])
    write(context_files / "logs/tech_pitch.json", {"pool_date": "2026-11-02", "entries": [{"code": "test.sh"}]})
    cards = decision_cards(context_files)["cards"]
    assert len(cards) == 1
    assert cards[0]["status"] == "待审批"
    assert cards[0]["src"] == "pitch_long"


@pytest.fixture
def handler(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "BASE", tmp_path)
    monkeypatch.setattr(server, "LOGS", tmp_path / "logs")
    monkeypatch.setattr(server, "OUTPUT", tmp_path / "output")
    monkeypatch.setattr(server, "DECISIONS", tmp_path / "logs/deck_decisions.json")
    instance = object.__new__(server.Handler)
    instance.path = "/api/decide"
    instance._send_json = lambda value, code=200: (code, value)
    # Background portfolio/pool mutation is separately tested with mocks.
    monkeypatch.setattr(server.threading.Thread, "start", lambda _self: None)
    return instance


def post(handler, body):
    handler._read_json = lambda: body
    return handler.do_POST()


def test_denied_or_broken_gate_never_writes_approval(handler, tmp_path, monkeypatch):
    monkeypatch.setattr(gate, "check_buy", lambda *a, **k: (False, "stale", {}))
    assert post(handler, {"code": "TEST.SH", "action": "buy"})[0] == 403
    monkeypatch.setattr(gate, "check_buy", lambda *a, **k: (_ for _ in ()).throw(ValueError("broken")))
    assert post(handler, {"code": "TEST.SH", "action": "buy"})[0] == 503
    assert not list(tmp_path.rglob("deck_decisions*.json"))


def test_request_id_replay_is_idempotent_and_undo_keeps_history(handler, tmp_path):
    body = {"code": "test.sh", "action": "drop", "request_id": "one-request"}
    first = post(handler, dict(body))
    second = post(handler, dict(body))
    assert first[0] == second[0] == 200
    assert second[1]["replayed"] is True
    assert first[1]["record"]["decision_id"] == second[1]["record"]["decision_id"]
    undone = post(handler, {"code": "TEST.SH", "action": "undo", "request_id": "undo-request"})
    assert undone[0] == 200
    records = server._decision_history()
    assert [r["action"] for r in records] == ["drop", "undo"]
    assert len(list((tmp_path / "logs").glob("deck_decisions*.json"))) == 2


def test_buy_uses_server_signal_date_and_replay_precedes_later_gate(handler, monkeypatch):
    context = {"expected_date": "2026-11-02", "timing": {"level": "适合买入"}, "score": 60, "sources": {}}
    monkeypatch.setattr(gate, "check_buy", lambda *a, **k: (True, "", context))
    body = {"code": "TEST.SH", "action": "buy", "request_id": "buy-once", "date": "2000-01-01", "ts": "2000-01-01"}
    first = post(handler, dict(body))
    assert first[0] == 200
    assert first[1]["record"]["date"] == "2026-11-02"
    assert first[1]["record"]["ts"] != "2000-01-01"
    monkeypatch.setattr(gate, "check_buy", lambda *a, **k: (False, "later blocked", {}))
    replay = post(handler, dict(body))
    assert replay[0] == 200 and replay[1]["replayed"]
    conflict = post(handler, {**body, "code": "DIFFERENT.SH"})
    assert conflict[0] == 409


def test_corrupt_history_is_not_overwritten(handler, tmp_path):
    path = tmp_path / "logs/deck_decisions.json"
    path.parent.mkdir()
    path.write_text("corrupt")
    assert post(handler, {"code": "TEST.SH", "action": "drop"})[0] == 500
    assert path.read_text() == "corrupt"


def test_newer_fixed_history_is_used_by_approval_and_cards(handler, tmp_path):
    import os
    folder = tmp_path / "logs"
    timestamped = folder / "deck_decisions_20261101.json"
    fixed = folder / "deck_decisions.json"
    write(timestamped, [{"code": "TEST.SH", "action": "buy"}])
    write(fixed, [{"code": "TEST.SH", "action": "undo"}])
    os.utime(timestamped, ns=(100, 100))
    os.utime(fixed, ns=(200, 200))
    assert server._latest_decisions() == fixed
    assert server._decision_history()[0]["action"] == "undo"
    write(folder / "pitch_v2.json", {"date": "2026-11-02", "pitch": [{"code": "TEST.SH"}]})
    assert decision_cards(tmp_path)["cards"][0]["status"] == "待审批"


def test_audit_route_resolves_report_directory(tmp_path, monkeypatch):
    report = tmp_path / "report"
    write(report / "data_audit_report_20261102.json", {"health": 80})
    monkeypatch.setitem(server.ROUTES, "/api/audit", report / "data_audit_report.json")
    assert server._resolve_route("/api/audit").name == "data_audit_report_20261102.json"


def test_signal_does_not_replace_missing_l2_cards_with_machine_buys(context_files, monkeypatch):
    from report import daily_signal as report
    import risk.data_audit as audit
    import data.pipeline_runtime as runtime
    monkeypatch.setattr(report, "BASE", context_files)
    monkeypatch.setattr(report, "OUT_DIR", context_files / "output")
    monkeypatch.setattr(report, "v3_portfolio", lambda date: {"regime_cash_ratio": 0, "codes": []})
    monkeypatch.setattr(report, "_regime_label", lambda date: "uptrend")
    monkeypatch.setattr(audit.DataAuditor, "gate", lambda self: (True, {"health": 100}))
    monkeypatch.setattr(audit.DataAuditor, "save_report", lambda *a: None)
    monkeypatch.setattr(runtime, "data_freshness", lambda *a, **k: FRESH)
    (context_files / "logs/pitch_v2.json").unlink()
    write(context_files / "output/pool_layers_20261102.json", {"decision": [{"code": "ALTERNATIVE.SH"}]})
    result = report.generate(date="2026-11-02")
    assert result["buy_order"] == []
    assert result["hold_plan"][0]["code"] == "ALTERNATIVE.SH"
