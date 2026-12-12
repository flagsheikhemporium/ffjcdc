# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Approval event tests keep all state under tmp_path and stub market-data reads."""
import json
from datetime import datetime, timedelta

import pytest

import strategy.portfolio as portfolio


@pytest.fixture
def isolated_portfolio(tmp_path, monkeypatch):
    (tmp_path / "logs").mkdir()
    monkeypatch.setattr(portfolio, "BASE", tmp_path)
    monkeypatch.setattr(portfolio, "DECISIONS_JSON", tmp_path / "logs/deck_decisions.json")
    monkeypatch.setattr(portfolio, "PORTFOLIO_JSON", tmp_path / "logs/portfolio.json")
    monkeypatch.setattr(portfolio, "MAX_POSITIONS", 5)
    monkeypatch.setattr(portfolio, "load_params", lambda: {"risk": {"decision_max_age_days": 7}})
    monkeypatch.setattr(portfolio, "_risk_map", lambda: {})
    monkeypatch.setattr(portfolio, "_load_stop_matrix", lambda: {})
    monkeypatch.setattr(portfolio, "_industry_of", lambda code: "")
    monkeypatch.setattr(portfolio, "_risk_gate", lambda *args: (True, "synthetic"))
    monkeypatch.setattr(portfolio, "_load_latest_trade_date", lambda: datetime.now().date().isoformat())
    monkeypatch.setattr(portfolio, "_otype_of", lambda code: "revalue")
    monkeypatch.setattr(portfolio, "_entry_price_of", lambda *args: (10.0, "synthetic"))
    monkeypatch.setattr(portfolio, "_name_of", lambda code: "Synthetic")
    return portfolio


def approval(identifier="buy-1", **changes):
    record = {"decision_id": identifier, "code": "TEST.SH", "action": "buy",
              "date": datetime.now().date().isoformat(), "ts": datetime.now().isoformat(timespec="microseconds")}
    record.update(changes)
    return record


def write_decisions(records):
    portfolio.DECISIONS_JSON.write_text(json.dumps(records), encoding="utf-8")


@pytest.mark.parametrize("legacy", [False, True])
def test_sold_position_is_not_recreated_by_the_same_approval(isolated_portfolio, legacy):
    record = approval()
    if legacy:
        record.pop("decision_id")
    write_decisions([record])
    assert portfolio.sync_from_decisions()["added"] == ["TEST.SH"]
    assert portfolio.sell("TEST.SH", 11)["ok"]
    assert portfolio.sync_from_decisions()["added"] == []
    assert not any(row["status"] == "holding" for row in portfolio._load()["positions"])


def test_new_approval_after_sale_can_open_a_new_position(isolated_portfolio):
    original = approval()
    write_decisions([original])
    portfolio.sync_from_decisions()
    portfolio.sell("TEST.SH", 11)
    new = approval("buy-2", ts=(datetime.now() + timedelta(seconds=1)).isoformat())
    write_decisions([original, new])
    assert portfolio.sync_from_decisions()["added"] == ["TEST.SH"]
    assert portfolio._load()["positions"][-1]["decision_id"] == "buy-2"


@pytest.mark.parametrize("action", ["drop", "undo"])
def test_latest_rejection_or_undo_prevents_older_buy_replay(isolated_portfolio, action):
    write_decisions([approval(), approval("cancel-1", action=action)])
    assert portfolio.sync_from_decisions()["added"] == []
    assert portfolio._load()["consumed_decisions"]["cancel-1"]["status"] == action


def test_old_string_date_is_expired_without_type_error(isolated_portfolio):
    write_decisions([approval(date="2020-01-01", ts="2020-01-01 12:00:00")])
    assert portfolio.sync_from_decisions()["skipped"] == ["TEST.SH"]
    assert portfolio._load()["consumed_decisions"]["buy-1"]["status"] == "expired"


def test_future_approval_is_not_consumed_as_a_buy(isolated_portfolio):
    write_decisions([approval(date="2099-01-01", ts="2099-01-01 12:00:00")])
    assert portfolio.sync_from_decisions()["skipped"] == ["TEST.SH"]
    assert portfolio._load()["consumed_decisions"]["buy-1"]["status"] == "future_date"


def test_legacy_exit_is_migrated_without_reopening(isolated_portfolio):
    old = approval()
    old.pop("decision_id")
    portfolio._save({"positions": [{"code": "TEST.SH", "status": "exit", "entry_date": old["date"],
                                    "decide_ts": old["ts"], "otype": "revalue", "stop_plan": {}}], "history": []})
    write_decisions([old])
    assert portfolio.sync_from_decisions()["added"] == []
    assert portfolio.decision_event_id(old) in portfolio._load()["consumed_decisions"]


def test_pending_undo_keeps_consumed_approval_and_new_event_is_required(isolated_portfolio, monkeypatch):
    monkeypatch.setattr(portfolio, "_entry_price_of", lambda *args: (None, None))
    original = approval()
    write_decisions([original])
    portfolio.sync_from_decisions()
    assert portfolio.undo_pending("TEST.SH") == 1
    assert portfolio.sync_from_decisions()["added"] == []
    write_decisions([original, approval("buy-2")])
    assert portfolio.sync_from_decisions()["added"] == ["TEST.SH"]


def test_delayed_undo_for_old_event_does_not_delete_new_pending_event(isolated_portfolio):
    portfolio._save({"positions": [{"code": "TEST.SH", "decision_id": "buy-2", "status": "holding",
                                    "entry_price": None, "entry_date": datetime.now().date().isoformat()}],
                     "history": [], "consumed_decisions": {"buy-1": {"status": "holding"}}})
    assert portfolio.undo_pending("TEST.SH", decision_ids=["buy-1"]) == 0
    assert portfolio.undo_pending("TEST.SH", decision_ids=[]) == 0
    assert portfolio._load()["positions"][0]["decision_id"] == "buy-2"
    assert portfolio.undo_pending("TEST.SH", decision_ids=["buy-2"]) == 1


def test_entry_reference_never_uses_same_day_close_or_another_adjustment(tmp_path, monkeypatch):
    import pandas as pd
    import data.cache as cache_module
    cache = cache_module.DailyCache(tmp_path / "bars.db")
    monkeypatch.setattr(cache_module, "CACHE_DIR", tmp_path)
    cache.put_daily("TEST.SH", pd.DataFrame([{"date": "2020-01-02", "open": 10, "close": 11}]))
    cache.put_daily("TEST.SH", pd.DataFrame([{"date": "2020-01-03", "open": 25}]), adjust="hfq")
    assert portfolio._entry_price_of("TEST.SH", "2020-01-02")[0] is None
    cache.put_daily("TEST.SH", pd.DataFrame([{"date": "2020-01-03", "open": 11.1,
                                              "preclose": 11, "volume": 100, "is_st": 0}]))
    assert portfolio._entry_price_of("TEST.SH", "2020-01-02")[0] == 11.1


@pytest.mark.parametrize("volume,price", [(0, 10), (100, 11)])
def test_suspension_or_limit_open_stays_pending(tmp_path, monkeypatch, volume, price):
    import pandas as pd
    import data.cache as cache_module
    cache = cache_module.DailyCache(tmp_path / "bars.db")
    monkeypatch.setattr(cache_module, "CACHE_DIR", tmp_path)
    cache.put_daily("TEST.SH", pd.DataFrame([{"date": "2020-01-03", "open": price,
                                              "preclose": 10, "volume": volume, "is_st": 0}]))
    assert portfolio._entry_price_of("TEST.SH", "2020-01-02")[0] is None
