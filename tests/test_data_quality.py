# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""停牌占位不冒充成交报价，无法确认的全零记录继续报告。"""
import sqlite3
from copy import deepcopy

import pytest

from data.cache import _SCHEMA
from risk.data_audit import DataAuditor


def _database(tmp_path, rows):
    path = tmp_path / "bars.db"
    with sqlite3.connect(path) as con:
        con.executescript(_SCHEMA)
        con.executemany(
            "INSERT INTO daily_bar(code,date,open,high,low,close,preclose,volume,amount,turn,pct_chg,is_st,adjust,source) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    return path


def _quote(code, date="2026-10-13", pct=0, st=0, adjust="qfq", **overrides):
    preclose = overrides.pop("preclose", 10)
    close = preclose * (1 + pct / 100) if pct is not None else preclose
    values = {"code": code, "date": date, "open": close, "high": close, "low": close,
              "close": close, "preclose": preclose, "volume": 100, "amount": 100 * close,
              "turn": 1, "pct_chg": pct, "is_st": st, "adjust": adjust, "source": "synthetic"}
    values.update(overrides)
    return tuple(values.values())


def _item(auditor, check_id):
    return next(item for item in auditor.items if item.id == check_id)


def test_suspensions_and_invalid_quotes_are_distinguished(tmp_path):
    path = tmp_path / "bars.db"
    with sqlite3.connect(path) as con:
        con.executescript(_SCHEMA)
        con.executemany(
            "INSERT INTO daily_bar(code,date,open,high,low,close,preclose,volume,amount,pct_chg,is_st,adjust,source) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", [
                ("SUSPEND.SH", "2026-10-13", 0, 0, 0, 10, 10, 0, 0, 0, 1, "qfq", "tushare"),
                ("UNKNOWN.SH", "2026-10-13", 0, 0, 0, 0, 10, 0, 0, -100, 0, "qfq", "tushare"),
                ("BAD.SH", "2026-10-13", 10, 9, 8, 10, 10, 100, 1000, 0, 0, "qfq", "test"),
            ])
    auditor = DataAuditor()
    auditor.bars_db = path
    auditor.check_price()
    item = next(item for item in auditor.items if item.id == "C1")
    assert "2 行异常报价" in item.detail
    assert "1 行确认为停牌占位" in item.detail
    with sqlite3.connect(path) as con:
        assert con.execute("SELECT close FROM daily_bar WHERE code='UNKNOWN.SH'").fetchone()[0] == 0


def test_auditor_read_cannot_create_missing_database(tmp_path):
    with pytest.raises(sqlite3.OperationalError):
        DataAuditor()._conn(tmp_path / "absent.db")
    assert not (tmp_path / "absent.db").exists()


def test_missing_delisted_sample_cannot_claim_full_coverage(tmp_path):
    path = tmp_path / "bars.db"
    with sqlite3.connect(path) as con:
        con.executescript(_SCHEMA)
    auditor = DataAuditor()
    auditor.bars_db = path
    auditor.delisted_csv = tmp_path / "missing_delisted.csv"
    auditor.check_completeness()
    item = next(item for item in auditor.items if item.id == "A3")
    assert item.status == "WARN"
    assert "无法确认" in item.detail
    assert "100.0%" not in item.detail


def test_price_limits_use_historical_board_and_st_rules_without_silent_exemptions(tmp_path):
    rows = [
        _quote("920001.BJ", pct=29.5),       # 原统一21%会误报
        _quote("830001.BJ", pct=-29.5),
        _quote("920002.BJ", pct=30.5),
        _quote("300001.SZ", date="2020-08-21", pct=15),
        _quote("300001.SZ", date="2020-08-24", pct=15),
        _quote("600001.SH", pct=8, st=0),
        _quote("600002.SH", pct=8, st=1),
        _quote("688001.SH", pct=19, st=1),   # 执行引擎板块规则优先
        _quote("600003.SH", pct=153300, preclose=.01),
    ]
    path = _database(tmp_path, rows)
    # 废弃旧的全局阈值不能再掩盖异常；第一条bar或极低昨收也不能被静默排除。
    auditor = DataAuditor({"thresholds": {"price_limit_over": 999999}})
    auditor.bars_db = path
    auditor.check_price()
    item = _item(auditor, "C4")
    assert item.status == "WARN"
    assert item.metrics["over_limit_rows"] == 4
    samples = {(r["code"], r["date"]) for r in item.metrics["samples"]}
    assert samples == {("920002.BJ", "2026-10-13"), ("300001.SZ", "2020-08-21"),
                       ("600002.SH", "2026-10-13"), ("600003.SH", "2026-10-13")}
    assert "不能自动豁免" in item.detail
    with sqlite3.connect(path) as con:
        assert con.execute("SELECT preclose FROM daily_bar WHERE code='600003.SH'").fetchone()[0] == .01


def test_price_limit_configuration_is_consumed_on_each_check(tmp_path, monkeypatch):
    import risk.data_audit as audit
    original_loader = audit.load_config
    cfg = deepcopy(original_loader("backtest"))
    cfg["price_limits"]["rules"].append({"prefixes": ["777"], "start": "2025-01-01", "rate": .40})
    monkeypatch.setattr(audit, "load_config", lambda name, **kwargs:
                        deepcopy(cfg) if name == "backtest" else original_loader(name, **kwargs))
    path = _database(tmp_path, [_quote("777001.TEST", pct=35)])
    auditor = DataAuditor()
    auditor.bars_db = path
    auditor.check_price()
    assert _item(auditor, "C4").status == "PASS"
    cfg["price_limits"]["rules"][-1]["rate"] = .30
    auditor.items = []
    auditor.check_price()
    assert _item(auditor, "C4").metrics["over_limit_rows"] == 1


def test_price_limit_counts_are_not_truncated_to_samples(tmp_path):
    path = _database(tmp_path, [_quote(f"600{i:03}.SH", pct=15) for i in range(12)])
    auditor = DataAuditor({"sample_rows": 2})
    auditor.bars_db = path
    auditor.check_price()
    metrics = _item(auditor, "C4").metrics
    assert metrics["over_limit_rows"] == metrics["over_limit_codes"] == 12
    assert len(metrics["samples"]) == 2


def test_missing_st_is_unknown_and_does_not_become_confirmed_st_limit_violation(tmp_path):
    path = _database(tmp_path, [_quote("600001.SH", pct=8, st=None)])
    auditor = DataAuditor()
    auditor.bars_db = path
    auditor.check_price()
    c4, c5 = _item(auditor, "C4"), _item(auditor, "C5")
    assert c4.metrics["over_limit_rows"] == 0
    assert c4.metrics["unknown_st_boundary_rows"] == 1
    assert c4.status == "WARN"
    assert c5.status == "FAIL"
    assert c5.metrics["unknown_rows"] == 1
    assert c5.metrics["st_rows"] == c5.metrics["non_st_rows"] == 0


@pytest.mark.parametrize("states,status,known,unknown,invalid", [
    ([0, 0], "WARN", 2, 0, 0),  # 分布不足是提示，不是独立证明标签失效
    ([0, 1], "PASS", 2, 0, 0),
    ([0, None], "FAIL", 1, 1, 0),
    ([0, 2], "FAIL", 1, 0, 1),
])
def test_st_known_unknown_invalid_are_separate(tmp_path, states, status, known, unknown, invalid):
    path = _database(tmp_path, [_quote(f"600{i:03}.SH", st=st) for i, st in enumerate(states)])
    auditor = DataAuditor()
    auditor.bars_db = path
    auditor.check_price()
    item = _item(auditor, "C5")
    assert item.status == status
    assert item.metrics["st_rows"] + item.metrics["non_st_rows"] == known
    assert item.metrics["unknown_rows"] == unknown
    assert item.metrics["invalid_rows"] == invalid


def test_zero_volume_and_missing_change_cannot_alone_prove_suspension(tmp_path):
    path = _database(tmp_path, [
        _quote("600001.SH", open=0, high=0, low=0, volume=0, amount=0),
        _quote("600002.SH", pct=None, volume=0, amount=0),
        _quote("600003.SH", pct=None),
        _quote("600004.SH", volume=0),
        _quote("600005.SH"),
    ])
    auditor = DataAuditor()
    auditor.bars_db = path
    auditor.check_price()
    item = _item(auditor, "C6")
    assert item.status == "WARN"
    assert item.metrics == {"confirmed_suspension_rows": 1, "unknown_state_rows": 3, "total_rows": 5}


def test_annual_coverage_exposes_missing_year_unknown_st_and_pre_turnover_boundary(tmp_path):
    path = _database(tmp_path, [
        _quote("600001.SH", date="2018-01-02"),
        _quote("600001.SH", date="2020-01-02", st=None, turn=None),
        _quote("600001.SH", date="2020-01-02", adjust="none"),
    ])
    auditor = DataAuditor({"coverage": {"start_date": "2018-01-01", "end_date": "2020-12-31"}})
    auditor.bars_db = path
    auditor.delisted_csv = tmp_path / "missing.csv"
    auditor.check_completeness()
    item = _item(auditor, "A5")
    years = item.metrics["years"]
    assert item.status == "WARN"
    assert [y["year"] for y in years] == [2018, 2019, 2020]
    assert [y["rows"] for y in years] == [1, 0, 1]
    assert years[0]["turnover_usable"] is False
    assert years[2]["turnover_date_eligible"] is True
    assert years[2]["turnover_usable"] is False
    assert item.metrics["missing_years"] == [2019]
    assert years[2]["st_known_pct"] == years[2]["turn_present_pct"] == 0
    assert item.metrics["full_history_verified"] is False
    assert "无法确认逐日完整性" in item.detail


def test_delisted_one_row_hit_is_not_full_historical_coverage(tmp_path):
    path = _database(tmp_path, [_quote("600001.SH", date="2020-01-02")])
    sample = tmp_path / "delisted.csv"
    sample.write_text("公司代码,终止上市日期\n600001,2020-01-03\n600002,2020-01-03\n", encoding="utf-8")
    auditor = DataAuditor({"coverage": {"start_date": "2020-01-01", "end_date": "2020-12-31"}})
    auditor.bars_db = path
    auditor.delisted_csv = sample
    auditor.check_completeness()
    item = _item(auditor, "A3")
    assert item.status == "WARN"
    assert item.metrics["sample_codes"] == 2
    assert item.metrics["missing_codes"] == item.metrics["insufficient_codes"] == 1
    assert item.metrics["minimum_history_coverage_pct"] == 0
    assert item.metrics["full_history_verified"] is False


def test_short_data_uses_one_adjustment_and_does_not_guess_cause(tmp_path):
    path = _database(tmp_path, [_quote("600001.SH", adjust=adjust) for adjust in ("qfq", "none")])
    auditor = DataAuditor({"thresholds": {"min_rows_per_stock": 2, "short_series_warn_max": 0}})
    auditor.bars_db = path
    auditor.delisted_csv = tmp_path / "missing.csv"
    auditor.check_completeness()
    item = _item(auditor, "A4")
    assert item.status == "WARN"
    assert "代码 1 个" in item.detail
    assert "不能推断短历史原因" in item.detail


def test_amount_trimmed_average_cannot_hide_unit_outliers(tmp_path):
    path = _database(tmp_path, [
        _quote("600001.SH", amount=1000),
        _quote("600002.SH", amount=1000000),
    ])
    auditor = DataAuditor()
    auditor.bars_db = path
    auditor.check_volume()
    item = _item(auditor, "D1")
    assert item.status == "WARN"
    assert item.metrics["trimmed_mean"] == 1
    assert item.metrics["excluded_pct"] == 50


def test_amount_audit_normalizes_mixed_sources_and_keeps_adjustments_separate(tmp_path):
    path = _database(tmp_path, [
        _quote("600001.SH", source="tushare", adjust="none", volume=1, amount=1),
        _quote("600002.SH", source="baostock", adjust="none", volume=100, amount=1000),
        _quote("600003.SH", source="baostock", adjust="qfq", volume=100, amount=2000),
    ])
    auditor = DataAuditor()
    auditor.bars_db = path
    auditor.check_volume()
    item = _item(auditor, "D1")
    groups = {(g["source"], g["adjust"]): g for g in item.metrics["groups"]}
    assert groups['tushare', 'none']['trimmed_mean'] == 1
    assert groups['tushare', 'none']['unit_ratio_multiplier'] == 10
    assert groups['baostock', 'none']['status'] == 'PASS'
    assert groups['baostock', 'qfq']['price_basis_verified'] is False
    assert item.status == 'WARN'  # 不能用未复权正常样本掩盖另一价格基准尚未确认


def test_missing_schema_is_fail_not_error_string_or_green_report(tmp_path, monkeypatch):
    import data.pipeline_runtime as runtime
    monkeypatch.setattr(runtime, "data_freshness", lambda *args: {"ok": False, "reason": "无表"})
    path = tmp_path / "bars.db"
    with sqlite3.connect(path):
        pass
    auditor = DataAuditor()
    auditor.bars_db = path
    result = auditor.run(quick=True)
    assert result["blocked"] is True
    assert result["n_fail"] >= 1
    errors = [i for i in result["items"] if i["id"].startswith("ERROR_")]
    assert errors and all(i["status"] == "FAIL" for i in errors)
    assert all("ERR:" not in i["detail"] for i in result["items"])


def test_shared_quality_masks_match_sql_and_never_mutate_quotes(tmp_path):
    import pandas as pd
    from data.bar_quality import (INVALID_OHLC_SQL, SUSPENSION_SQL,
                                  confirmed_suspension_mask, invalid_ohlc_mask, tradable_bar_mask)
    path = _database(tmp_path, [
        _quote("600001.SH"),
        _quote("600002.SH", open=0, high=0, low=0, volume=0, amount=0),
        _quote("600003.SH", pct=None, volume=0, amount=0),
        _quote("600004.SH", pct=-100, open=0, high=0, low=0, volume=0, amount=0),
        _quote("600005.SH", high=9),
        _quote("600006.SH", close=None),
        _quote("600007.SH", open=float("inf"), high=float("inf")),
        _quote("600008.SH", open=0, high=0, low=0, close=float("inf"),
               preclose=float("inf"), volume=0, amount=0),
    ])
    with sqlite3.connect(path) as con:
        bars = pd.read_sql_query("SELECT * FROM daily_bar ORDER BY code", con)
        sql_suspensions = [bool(row[0]) for row in con.execute(
            f"SELECT COALESCE({SUSPENSION_SQL},0) FROM daily_bar ORDER BY code")]
        sql_invalid = [bool(row[0]) for row in con.execute(
            f"SELECT ({INVALID_OHLC_SQL}) AND NOT COALESCE({SUSPENSION_SQL},0) FROM daily_bar ORDER BY code")]
    before = bars.copy(deep=True)
    assert confirmed_suspension_mask(bars).tolist() == sql_suspensions
    assert invalid_ohlc_mask(bars).tolist() == sql_invalid
    assert tradable_bar_mask(bars).tolist() == [True, False, False, False, False, False, False, False]
    pd.testing.assert_frame_equal(bars, before)


def test_missing_suspension_fields_cannot_exempt_zero_quote():
    import pandas as pd
    from data.bar_quality import confirmed_suspension_mask, invalid_ohlc_mask
    bars = pd.DataFrame([{"open": 0, "high": 0, "low": 0, "close": 10}])
    assert invalid_ohlc_mask(bars).tolist() == [True]
    with pytest.raises(ValueError, match="缺少字段"):
        confirmed_suspension_mask(bars)
