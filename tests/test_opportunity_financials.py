# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Financial/risk regressions use only synthetic databases in pytest temp dirs."""
import copy
import json
from pathlib import Path
import sqlite3

import pandas as pd
import pytest
import yaml

from data import config as configuration
from data.opportunity_financials import financial_snapshot
from factors.opportunities import scan
from risk import stock_risk

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def finance_environment(tmp_path, monkeypatch):
    folder = tmp_path / "config"
    folder.mkdir()
    for name in ("opportunities", "stock_risk"):
        (folder / f"{name}.yaml.example").write_text((ROOT / f"config/{name}.yaml.example").read_text())
    cfg = configuration.load_config("opportunities")
    for spec in cfg["financials"].values():
        spec["minimum_period_coverage"] = 1
    (folder / "opportunities.yaml").write_text(yaml.safe_dump(cfg))
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setattr(configuration, "CONFIG_DIR", folder)
    monkeypatch.setattr(scan, "CACHE_DIR", cache)
    return cache, cfg


def quality_db(cache, rows, *, legacy=False):
    date_column = "pub_date" if legacy else "ann_date"
    with sqlite3.connect(cache / "finance_quality.db") as con:
        con.execute(f"CREATE TABLE quality (code TEXT, period TEXT, {date_column} TEXT, roe_avg REAL, gp_margin REAL, "
                    "np_margin REAL, current_ratio REAL, liability_to_asset REAL, cfo_to_np REAL, cfo_to_or REAL)")
        con.executemany("INSERT INTO quality VALUES (?,?,?,?,?,?,?,?,?,?)", rows)


def income_db(cache, rows, *, legacy=False):
    db, table, period = ("finance.db", "finance_report", "period") if legacy else ("finance_ts.db", "financials_ts", "end_date")
    date_column = "" if legacy else ", ann_date TEXT"
    with sqlite3.connect(cache / db) as con:
        con.execute(f"CREATE TABLE {table} (code TEXT, {period} TEXT, roe REAL, sq_net_yoy REAL, sq_rev_yoy REAL, n_income REAL{date_column})")
        placeholders = ",".join("?" for _ in rows[0])
        con.executemany(f"INSERT INTO {table} VALUES ({placeholders})", rows)


def test_requested_as_of_excludes_future_periods_and_revisions(finance_environment):
    cache, cfg = finance_environment
    income_db(cache, [
        ("600001.SH", "2025-03-31", .1, .2, .3, 1, "2025-04-20"),
        ("600001.SH", "2025-03-31", .9, .9, .9, 9, "2026-01-20"),
        ("600001.SH", "2026-03-31", .8, .8, .8, 8, "2026-04-20"),
    ])
    result = financial_snapshot("fundamentals", "2025-12-31", cache_dir=cache)
    assert len(result["rows"]) == 1
    assert result["rows"][0]["period"] == "2025-03-31"
    assert result["rows"][0]["roe"] == .1
    loaded = scan.load_fundamentals("2025-12-31")
    assert loaded.loc["600001", "roe"] == .1
    assert loaded.attrs["evidence"]["as_of"] == "2025-12-31"


def test_old_finance_and_mixed_pub_date_never_become_pit(finance_environment):
    cache, cfg = finance_environment
    income_db(cache, [("600001.SH", "2025-03-31", .1, .2, .3, 1)], legacy=True)
    quality_db(cache, [("600001.SH", "2025-03-31", "2025-03-31", .1, .3, .2, 2, .3, 1, .2)], legacy=True)
    assert financial_snapshot("fundamentals", "2026-11-02", cache_dir=cache)["rows"] == []
    assert financial_snapshot("quality", "2026-11-02", cache_dir=cache)["rows"] == []
    tampered = copy.deepcopy(cfg)
    tampered["financials"]["quality"]["sources"][0]["announcement_column"] = "pub_date"
    assert financial_snapshot("quality", "2026-11-02", cache_dir=cache, config=tampered)["rows"] == []
    result = stock_risk.check_one("600001.SH", "2026-11-02", cache_dir=cache)
    assert result["level"] == "NO_DATA"


def test_conflicting_same_notice_versions_are_not_arbitrarily_selected(finance_environment):
    cache, _ = finance_environment
    income_db(cache, [
        ("600001.SH", "2025-03-31", .1, .2, .3, 1, "2025-04-20"),
        ("600001.SH", "2025-03-31", .9, .9, .9, 9, "2025-04-20"),
    ])
    result = financial_snapshot("fundamentals", "2026-11-02", cache_dir=cache)
    assert result["rows"] == []
    assert result["evidence"]["rejected"]["conflicting_versions"] == 1


def test_single_batch_and_scan_share_beneish_and_keep_known_block(finance_environment, monkeypatch):
    cache, _ = finance_environment
    quality_db(cache, [
        ("600001.SH", "2025-12-31", "2026-03-20", .5, .9, .2, .8, .8, .7, .2),
        ("600001.SH", "2026-03-31", "2026-04-20", .5, .02, .2, .8, .8, .7, .2),
    ])
    income_db(cache, [("600001.SH", "2026-03-31", .5, .2, .1, 1, "2026-04-20")])
    monkeypatch.setattr(stock_risk, "CACHE_DIR", cache)
    first = stock_risk.check_one("600001.SH", "2026-11-02", cache_dir=cache)
    batch = stock_risk.risk_snapshot(["600001.SH"], "2026-11-02", cache_dir=cache)["by_code"]["600001.SH"]
    assert first == batch == scan.batch_check_one("600001.SH", "2026-11-02")
    assert first["level"] == "BLOCK" and first["score"] == 60
    assert first["beneish"]["level"] == "HIGH"
    assert first["period"] == "2026-03-31"
    assert first["evidence"]["ann_date"] == "2026-04-20"
    assert not list(cache.parent.rglob("stock_risk_map*.json"))
    from risk import beneish
    compatible = beneish.check_one("600001.SH", "2026-11-02", cache_dir=cache)
    assert compatible['m_score'] == first['beneish']['m_score']
    assert compatible['evidence'] == first['evidence']
    assert beneish.compute_map(as_of="2026-11-02", cache_dir=cache)["600001.SH"] == compatible


def test_missing_financials_leave_technical_scanner_operational(finance_environment, monkeypatch):
    _, _cfg = finance_environment
    days = pd.date_range("2025-01-01", periods=321)
    prices = pd.DataFrame({"600001.SH": range(10, 331)}, index=days)
    volumes = pd.DataFrame({"600001.SH": [100.] * len(days)}, index=days)
    basic = pd.DataFrame({"name": ["合成"], "industry": ["合成"]}, index=["600001.SH"])
    monkeypatch.setattr(scan, "load_valuation", lambda date: {})
    fin = scan.load_fundamentals("2025-12-31")
    result = scan.compute_factors(prices, volumes, fin, basic, set(), date="2025-12-31")
    assert pd.isna(result.loc["600001.SH", "roe"])
    assert pd.isna(result.loc["600001.SH", "liability"])
    assert result.loc["600001.SH", "non_lowprice"] == 1
    for name in ("value", "revalue", "event", "quality_gap"):
        assert not scan.triggers()[name](result.loc["600001.SH"])


def test_missing_database_is_not_created(finance_environment):
    cache, _ = finance_environment
    result = financial_snapshot("quality", "2026-11-02", cache_dir=cache)
    assert result["rows"] == []
    assert list(cache.iterdir()) == []


def test_publication_boundary_and_coverage_are_applied_after_as_of(finance_environment):
    cache, cfg = finance_environment
    quality_db(cache, [
        ("600001.SH", "2026-03-31", "2026-03-31", .1, .3, .2, 2, .3, 1, .2),
        ("600002.SH", "2026-03-31", "2026-04-20", .1, .3, .2, 2, .3, 1, .2),
        ("600003.SH", "2026-03-31", "2026-04-21", .1, .3, .2, 2, .3, 1, .2),
    ])
    cfg["financials"]["quality"]["minimum_period_coverage"] = 2
    assert not financial_snapshot("quality", "2026-04-20", cache_dir=cache, config=cfg)["rows"]
    rows = financial_snapshot("quality", "2026-04-21", cache_dir=cache, config=cfg)["rows"]
    assert {row["code"] for row in rows} == {"600002.SH", "600003.SH"}


def test_long_card_rechecks_the_same_service_and_excludes_block(tmp_path, monkeypatch):
    from factors.opportunities import pitch_v2 as pitch
    from factors.opportunities import shortterm_hook
    pool = tmp_path / "synthetic_pool.json"
    pool.write_text(json.dumps({"date": "2026-11-02", "pitch": [
        {"code": "600001.SH", "otype": "value", "score": 90, "risk_level": "PASS"}]}))
    calls = []
    def shared_risk(as_of=None, codes=None):
        calls.append((as_of, codes))
        return {"600001.SH": {"level": "BLOCK", "score": 60, "flags": []}}
    monkeypatch.setattr(pitch, "load_risk_map", shared_risk)
    monkeypatch.setattr(pitch, "_holdout_one", lambda code: pytest.fail("BLOCK must not reach historical evidence"))
    monkeypatch.setattr(pitch, "OUT_FILE", tmp_path / "synthetic_card.json")
    monkeypatch.setattr(shortterm_hook, "one_word_disclosure", lambda rows: 0)
    result, _ = pitch.build(pool)
    assert calls == [("2026-11-02", ["600001.SH"])]
    assert result["pitch"] == []
