"""Read-only risk checks use synthetic holdings and bars; no real orders/data."""
import copy
import json
import os
import sqlite3

import pandas as pd
import pytest

from risk import take_profit_check as tp


@pytest.fixture
def position():
    return {"code": "SYNTH.SH", "name": "合成持仓", "otype": "value", "status": "holding",
            "entry_date": "2026-10-26", "entry_price": 10}


def bars(close=11, high=None):
    return pd.DataFrame({"date": ["2026-10-26", "2026-10-27", "2026-10-28", "2026-10-29", "2026-10-30"],
                         "open": [10] * 5, "high": [high or close] * 5,
                         "low": [min(10, close)] * 5, "close": [close] * 5})


def _setup(tmp_path, monkeypatch, position, frame):
    monkeypatch.setattr(tp, "OUT_DIR", tmp_path)
    monkeypatch.setattr(tp.portfolio, "_load", lambda: {"positions": [copy.deepcopy(position)]})
    monkeypatch.setattr(tp, "_latest_bars", lambda *args: frame.copy())


def test_alert_is_success_not_pipeline_failure(tmp_path, monkeypatch, position, capsys):
    _setup(tmp_path, monkeypatch, position, bars(close=20))
    assert tp.main([]) == 0
    result = json.loads((tmp_path / "take_profit_signals.json").read_text())
    assert result["status"] == "success" and result["n_alerts"] == 1
    assert result["alerts"][0]["signals"][0]["type"] == "target"
    assert '"status": "success"' in capsys.readouterr().out


def test_insufficient_bars_returns_failed_evidence_without_ret_keyerror(tmp_path, monkeypatch, position, capsys):
    _setup(tmp_path, monkeypatch, position, bars().iloc[:0])
    assert tp.main([]) == 1
    result = json.loads((tmp_path / "take_profit_signals.json").read_text())
    assert result["status"] == "failed" and result["positions"][0]["status"] == "insufficient_data"
    assert result["n_alerts"] == 0 and result["errors"]
    assert "收益未知" in capsys.readouterr().out


def test_database_error_has_nonzero_exit_and_structured_error(tmp_path, monkeypatch, position):
    _setup(tmp_path, monkeypatch, position, bars())
    def broken(*args):
        raise sqlite3.OperationalError("synthetic missing table")
    monkeypatch.setattr(tp, "_latest_bars", broken)
    assert tp.main([]) == 1
    result = json.loads((tmp_path / "take_profit_signals.json").read_text())
    assert result["errors"][0]["code"] == "SYNTH.SH"
    assert "OperationalError" in result["errors"][0]["error"]


def test_no_holdings_is_success_and_uses_shared_loader(tmp_path, monkeypatch):
    monkeypatch.setattr(tp, "OUT_DIR", tmp_path)
    monkeypatch.setattr(tp.portfolio, "_load", lambda: {"positions": []})
    monkeypatch.setattr(tp, "_latest_bars", lambda *args: pytest.fail("no position needs quotes"))
    assert tp.main([]) == 0
    result = json.loads((tmp_path / "take_profit_signals.json").read_text())
    assert result["n_positions"] == 0 and result["errors"] == []


def test_matrix_is_dynamic_and_trigger_order_is_preserved(monkeypatch, position):
    cfg = copy.deepcopy(tp._config())
    monkeypatch.setattr(tp, "_latest_bars", lambda *args: bars(close=11, high=15))
    cfg["rules"]["value"]["target_pct"] = .05
    result = tp.check_position(position, config=cfg)
    # Both target and drawdown apply: original target-first behavior remains.
    assert result["signals"][0]["type"] == "target"
    cfg["rules"]["value"]["target_pct"] = .70
    result = tp.check_position(position, config=cfg)
    assert result["signals"][0]["type"] == "pullback"


@pytest.mark.parametrize("close,expected", [(104, "time"), (105, "hold")])
def test_time_take_profit_retains_strict_five_percent_rule(monkeypatch, position, close, expected):
    position.update(entry_date="2026-01-01", entry_price=100)
    monkeypatch.setattr(tp, "_latest_bars", lambda *args: bars(close=close, high=close))
    result = tp.check_position(position)
    assert result["signals"][0]["type"] == expected


def test_prior_entry_high_is_not_used_for_pullback(monkeypatch, position):
    frame = bars(close=10.8, high=11)
    frame.loc[0, "date"] = "2026-10-23"
    frame.loc[0, "high"] = 50
    monkeypatch.setattr(tp, "_latest_bars", lambda *args: frame)
    result = tp.check_position(position)
    assert result["max_high"] == 11 and result["signals"][0]["type"] == "hold"


def test_latest_decision_undo_and_latest_pitch_replace_old_sources(tmp_path, monkeypatch):
    folder = tmp_path / "logs"
    folder.mkdir()
    (folder / "deck_decisions.json").write_text(json.dumps([
        {"code": "SYNTH.SH", "action": "buy", "otype": "breakout"},
        {"code": "SYNTH.SH", "action": "undo"}]))
    old = folder / "pitch_v2_old.json"
    old.write_text(json.dumps({"pitch": [{"code": "SYNTH.SH", "otype": "event"}]}))
    newer = folder / "pitch_v2_20261103.json"
    newer.write_text(json.dumps({"pitch": [{"code": "SYNTH.SH", "otype": "value"}]}))
    os.utime(old, ns=(1, 1))
    monkeypatch.setattr(tp, "BASE", tmp_path)
    result = tp._lookup_otype("SYNTH.SH")
    assert result["otype"] == "value" and result["src"] == newer.name


def test_current_buy_metadata_is_used_but_malformed_latest_is_not_hidden(tmp_path, monkeypatch):
    folder = tmp_path / "logs"
    folder.mkdir()
    decisions = folder / "deck_decisions.json"
    decisions.write_text(json.dumps([{"code": "SYNTH.SH", "action": "buy", "otype": "revalue"}]))
    monkeypatch.setattr(tp, "BASE", tmp_path)
    assert tp._lookup_otype("SYNTH.SH")["otype"] == "revalue"
    decisions.write_text("broken JSON")
    with pytest.raises(ValueError):
        tp._lookup_otype("SYNTH.SH")


def test_invalid_config_is_structured_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(tp, "OUT_DIR", tmp_path)
    monkeypatch.setattr(tp, "load_config", lambda *args, **kwargs: {})
    assert tp.main([]) == 1
    result = json.loads((tmp_path / "take_profit_signals.json").read_text())
    assert result["status"] == "failed" and "配置" in result["errors"][0]["error"]


def test_bar_reader_observes_wal_and_does_not_create_database(tmp_path, monkeypatch):
    monkeypatch.setattr(tp, "resolve_cache_dir", lambda: tmp_path)
    with pytest.raises(sqlite3.OperationalError):
        tp._latest_bars("SYNTH.SH", 5)
    assert not (tmp_path / "bars.db").exists()
    con = sqlite3.connect(tmp_path / "bars.db")
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE daily_bar(code,date,adjust,open,high,low,close)")
        con.execute("INSERT INTO daily_bar VALUES ('SYNTH.SH','2026-11-03','qfq',10,12,9,11)")
        con.commit()
        assert tp._latest_bars("SYNTH.SH", 5).iloc[-1]["close"] == 11
    finally:
        con.close()


def test_pending_entry_never_invents_a_fill_or_requests_quotes(monkeypatch, position):
    position['entry_price'] = None
    monkeypatch.setattr(tp, '_latest_bars', lambda *args: pytest.fail('pending fill must not be inferred from bars'))
    result = tp.check_position(position)
    assert result['status'] == 'pending' and result['entry_price'] is None
    assert not result['assessment_complete']
    assert all(signal['type'] == 'info' for signal in result['signals'])


@pytest.mark.parametrize('entry_date,entry_price', [(None, 10), ('not-a-date', 10), ('2026-10-26', -1)])
def test_invalid_fill_evidence_is_unavailable_without_exit_signal(monkeypatch, position, entry_date, entry_price):
    position.update(entry_date=entry_date, entry_price=entry_price)
    monkeypatch.setattr(tp, '_latest_bars', lambda *args: pytest.fail('invalid fill cannot be evaluated'))
    result = tp.check_position(position)
    assert result['status'] == 'unavailable' and not result['assessment_complete']
    assert all(signal['type'] == 'info' for signal in result['signals'])


def test_pending_holding_is_counted_without_false_take_profit_alert(tmp_path, monkeypatch, position):
    position['entry_price'] = None
    _setup(tmp_path, monkeypatch, position, bars(close=50, high=60))
    result = tp.run()
    assert result['status'] == 'success' and result['n_pending'] == 1 and result['n_alerts'] == 0
    assert result['positions'][0]['status'] == 'pending'
