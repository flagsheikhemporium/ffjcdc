"""Free-source validation uses synthetic provider responses and temporary caches."""
import copy
import sys
from datetime import datetime
from types import SimpleNamespace

import pandas as pd
import pytest

from data import daily_sources as sources
from data import pipeline_runtime
from data.cache import DailyCache
from data.config import load_config


def frame(dates, closes):
    return pd.DataFrame({"date": dates, "open": closes, "high": closes, "low": closes,
                         "close": closes, "preclose": [None] + closes[:-1],
                         "volume": 100, "amount": 1000, "turn": None, "pct_chg": None, "is_st": None})


def test_qfq_append_scales_to_local_anchor_without_rewriting_old_prices():
    old = frame(["2026-10-28", "2026-10-29", "2026-10-30"], [10, 11, 12])
    incoming = frame(["2026-10-28", "2026-10-29", "2026-10-30", "2026-11-02"], [20, 22, 24, 26])
    aligned, metadata = sources.align_to_cached_qfq(incoming, old)
    assert aligned.close.tolist() == [13]
    assert aligned.preclose.tolist() == [12]
    assert metadata["scale"] == 0.5
    assert old.close.tolist() == [10, 11, 12]


@pytest.mark.parametrize("incoming", [frame(["2026-11-02"], [20]),
                                      frame(["2026-10-28", "2026-10-29", "2026-10-30"], [20, 35, 24])])
def test_missing_or_conflicting_qfq_anchors_are_rejected(incoming):
    old = frame(["2026-10-28", "2026-10-29", "2026-10-30"], [10, 11, 12])
    with pytest.raises(ValueError):
        sources.align_to_cached_qfq(incoming, old)


def configuration(tmp_path, batch_size=100):
    config = copy.deepcopy(load_config("daily_sources"))
    for key in ("checkpoint_file", "report_file", "universe_file"):
        config[key] = str(tmp_path / (key + ".json"))
    config["circuit_breaker"]["backoff_file"] = str(tmp_path / "backoff.json")
    config["batch_size"] = batch_size
    config["parallel_workers"] = 1
    config["minimum_anchor_points"] = 1
    config["universe"]["markets"] = ["SH", "SZ"]
    return config


@pytest.fixture
def small_coverage(monkeypatch):
    monkeypatch.setattr(pipeline_runtime, "load_params", lambda: {"data": {"minimum_daily_coverage": 1}})


def test_free_route_falls_back_and_persists_aligned_null_st(tmp_path, small_coverage):
    cache = DailyCache(tmp_path / "bars.db")
    cache.put_daily("600001.SH", frame(["2026-10-30"], [10]), source="baostock")
    calls = []
    def download(source, task, timeout, **kwargs):
        calls.append(source)
        if source in ("tencent", "baostock"):
            raise TimeoutError("synthetic network timeout")
        return frame(["2026-10-30", "2026-11-02"], [20, 22])
    result = sources.run_update(configuration(tmp_path), cache=cache, codes=["600001.SH"],
                                now=datetime(2026, 11, 2, 18), download=download)
    assert calls == ["tencent", "baostock", "akshare"]
    assert result["status"] == "success"
    stored = cache.get_daily("600001.SH")
    assert stored.close.tolist() == [10, 11]
    assert stored.is_st.isna().all()
    assert stored.turn.isna().all()


def test_batch_checkpoint_resumes_next_symbol(tmp_path, small_coverage):
    cache = DailyCache(tmp_path / "bars.db")
    config = configuration(tmp_path, batch_size=1)
    calls = []
    def download(source, task, timeout, **kwargs):
        calls.append(kwargs["code"])
        return frame(["2026-11-02"], [10])
    arguments = dict(config=config, cache=cache, codes=["600001.SH", "600002.SH"],
                     now=datetime(2026, 11, 2, 18), download=download)
    first = sources.run_update(**arguments)
    assert first["next_index"] == 1
    second = sources.run_update(**arguments)
    assert calls == ["600001.SH", "600002.SH"]
    assert second["next_index"] == 0


def test_checkpoint_keeps_universe_progress_across_trading_days(tmp_path, small_coverage):
    cache = DailyCache(tmp_path / "bars.db")
    config = configuration(tmp_path, batch_size=1)
    calls = []
    def download(source, task, timeout, **kwargs):
        calls.append(kwargs["code"])
        return frame([kwargs["end"]], [10])
    arguments = dict(config=config, cache=cache, codes=["600001.SH", "600002.SH"], download=download)
    sources.run_update(**arguments, now=datetime(2026, 11, 2, 18))
    sources.run_update(**arguments, now=datetime(2026, 11, 3, 18))
    assert calls == ["600001.SH", "600002.SH"]


def test_full_batch_wraps_saved_cursor_to_cover_head_and_tail(tmp_path, small_coverage):
    import hashlib
    from data.pipeline_runtime import atomic_json
    cache = DailyCache(tmp_path / 'bars.db')
    codes = ['600001.SH', '600002.SH', '600003.SH']
    for code in codes:
        cache.put_daily(code, frame(['2026-11-02'], [10]))
    config = configuration(tmp_path, batch_size=len(codes))
    atomic_json(config['checkpoint_file'], {'universe_signature': hashlib.sha256('\n'.join(codes).encode()).hexdigest(),
                                           'next_index': 1})
    calls = []
    def download(source, task, timeout, **kwargs):
        calls.append(kwargs['code'])
        return frame(['2026-11-02', '2026-11-03'], [10, 11])
    result = sources.run_update(config, cache=cache, codes=codes, now=datetime(2026, 11, 3, 18), download=download)
    assert calls == [codes[1], codes[2], codes[0]]
    assert result['remaining_count'] == 0 and result['next_index'] == 1


def test_owner_budget_expiration_does_not_open_provider_circuit(tmp_path, small_coverage):
    cache = DailyCache(tmp_path / 'bars.db')
    config = configuration(tmp_path)
    config['run_budget_s'] = 5
    clock = [0.0]
    def download(*args, **kwargs):
        clock[0] = 6.0
        raise TimeoutError('tencent daily 超时(0.1s)')
    result = sources.run_update(config, cache=cache, codes=['600001.SH'],
                                now=datetime(2026, 11, 3, 18), clock=lambda: clock[0], download=download)
    assert result['status'] == 'partial'
    assert result['source_results'][0]['status'] == 'skipped'
    assert all(not health.get('circuit_open') for health in result['source_health'].values())


def test_empty_source_cannot_report_updated_success(tmp_path, small_coverage):
    cache = DailyCache(tmp_path / "bars.db")
    result = sources.run_update(configuration(tmp_path), cache=cache, codes=["600001.SH"],
                                now=datetime(2026, 11, 2, 18), download=lambda *a, **k: pd.DataFrame())
    assert result["status"] != "success"
    assert result["written_rows"] == 0
    assert result["rejected_codes"] == ["600001.SH"]


def test_free_capabilities_cover_bj_without_requiring_token_and_disclose_missing_st():
    result = sources.capabilities()
    assert "BJ" not in result["coverage_gaps"]
    assert [source["id"] for source in result["sources"] if source["enabled"]] == ["tencent", "baostock", "akshare"]
    assert "is_st" in result["sources"][0]["missing_fields"]


@pytest.mark.parametrize("raw,expected", [("600519", "600519.SH"), ("000001", "000001.SZ"),
                                         ("300001", "300001.SZ"), ("830001", "830001.BJ"),
                                         ("430001", "430001.BJ"), ("920001", "920001.BJ"),
                                         ("invalid", None)])
def test_free_universe_preserves_exchange_identity(raw, expected):
    assert sources._universe_code(raw) == expected


def test_invalid_ohlc_relationship_is_rejected_before_write():
    incoming = frame(["2026-11-02"], [10])
    incoming.loc[0, "high"] = 9
    with pytest.raises(ValueError, match="OHLC"):
        sources.align_to_cached_qfq(incoming, None)


def test_legacy_ensure_can_prepend_without_rewriting_old_basis(tmp_path, monkeypatch):
    from data import fetcher_baostock
    cache = DailyCache(tmp_path / "bars.db")
    cache.put_daily("600001.SH", frame(["2026-10-28", "2026-10-29", "2026-10-30"], [10, 11, 12]))
    incoming = frame(["2026-10-27", "2026-10-28", "2026-10-29", "2026-10-30", "2026-11-02"], [18, 20, 22, 24, 26])
    monkeypatch.setattr(fetcher_baostock, "fetch_daily", lambda *args, **kwargs: incoming)
    stored = fetcher_baostock.ensure_daily("600001.SH", "2026-10-27", "2026-11-02", cache=cache)
    assert stored.close.tolist() == [9, 10, 11, 12, 13]


@pytest.mark.parametrize("code,volume,expected", [("000001.SZ", "100", 10000),
                                                  ("688001.SH", "100", 100),
                                                  ("689009.SH", "100", 100),
                                                  ("920002.BJ", "100", 10000)])
def test_tencent_a_share_units_preserve_turn_and_unknown_st(monkeypatch, code, volume, expected):
    import json
    from data import fetcher_tencent
    symbol = code[-2:].lower() + code[:6]
    payload = {"code": 0, "data": {symbol: {"qfqday": [
        ["2026-10-30", "10", "10", "10", "10", volume, {}, "1.2", "100"],
        ["2026-11-02", "11", "11", "11", "11", volume, {}, "1.4", "110"]]}}}
    monkeypatch.setattr(fetcher_tencent.shutil, "which", lambda name: "/usr/bin/curl")
    monkeypatch.setattr(fetcher_tencent.subprocess, "run", lambda *args, **kwargs:
                        SimpleNamespace(returncode=0, stdout=json.dumps(payload).encode()))
    result = fetcher_tencent.fetch_daily(code, "2026-10-30", "2026-11-02")
    assert result.volume.tolist() == [expected, expected]
    assert result.amount.tolist() == [1000000, 1100000]
    assert result.turn.tolist() == [1.2, 1.4]
    assert result.pct_chg.iloc[1] == pytest.approx(10)
    assert result.is_st.isna().all()


def test_akshare_percentage_units_and_unknown_st(monkeypatch):
    import data.fetcher_akshare as fetcher
    response = pd.DataFrame({"date": ["2026-10-30", "2026-11-02"], "open": [10, 11],
                             "high": [10, 11], "low": [10, 11], "close": [10, 11],
                             "volume": [100, 200], "amount": [1000, 2200], "turnover": [0.01, 0.02]})
    import data.fetcher_sina
    monkeypatch.setattr(data.fetcher_sina, 'fetch_daily', lambda *args, **kwargs: response)
    result = fetcher.fetch_daily("600001.SH", retries=0)
    assert result.pct_chg.iloc[1] == pytest.approx(10)
    assert result.turn.tolist() == [1, 2]
    assert result.is_st.isna().all()


def test_baostock_does_not_convert_missing_st_to_non_st(monkeypatch):
    import data.fetcher_baostock as fetcher
    class Query:
        error_code = "0"
        fields = ["date", "open", "high", "low", "close", "preclose", "volume", "amount", "turn", "pctChg", "isST"]
        available = True
        def next(self):
            if self.available:
                self.available = False
                return True
            return False
        def get_row_data(self):
            return ["2026-11-02", "10", "10", "10", "10", "10", "100", "1000", "", "0", ""]
    monkeypatch.setitem(sys.modules, "baostock", SimpleNamespace(query_history_k_data_plus=lambda *a, **k: Query()))
    monkeypatch.setattr(fetcher, "_ensure_login", lambda: None)
    monkeypatch.setattr(fetcher, "_rate_limit", lambda: None)
    result = fetcher.fetch_daily("600001.SH", max_retry=1)
    assert pd.isna(result.is_st.iloc[0])
    assert pd.isna(result.turn.iloc[0])


def test_budget_limits_each_download_and_saves_progress(tmp_path, small_coverage):
    cache = DailyCache(tmp_path / "bars.db")
    config = configuration(tmp_path)
    config.update(run_budget_s=10, per_symbol_timeout_s=4)
    elapsed = [0.0]
    allowances = []
    def clock():
        return elapsed[0]
    def download(source, task, timeout, **kwargs):
        allowances.append(timeout)
        elapsed[0] += timeout
        return frame(["2026-11-02"], [10])
    result = sources.run_update(config, cache=cache,
                                codes=[f"60000{i}.SH" for i in range(1, 6)],
                                now=datetime(2026, 11, 2, 18), clock=clock, download=download)
    assert allowances == [4, 4, 2]
    assert result["next_index"] == 3
    assert result["remaining_count"] == 2
    assert result["status"] == "partial"


def test_standalone_source_respects_the_pipeline_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(sources, "BASE", tmp_path)
    monkeypatch.setattr(sources, "run_update", lambda: {"status": "success"})
    with sources.process_lock(tmp_path / "data/logs/daily_pipeline.lock"):
        assert sources.main([]) == 1
        assert sources.main(["--allow-pipeline-lock"]) == 0


def test_persistent_network_process_is_reused_and_closed():
    pool = sources.DownloadPool()
    try:
        for _ in range(2):
            with pytest.raises(RuntimeError, match="未知日线源"):
                pool("synthetic_unknown_source", "daily", 10)
        assert len(pool.sessions) == 1
        process = pool.sessions[0][0]
        assert process.is_alive()
    finally:
        pool.close()
    assert not process.is_alive()


def test_conflicting_cache_basis_stops_source_hopping(tmp_path, small_coverage):
    cache = DailyCache(tmp_path / "bars.db")
    cache.put_daily("600001.SH", frame(["2026-10-29", "2026-10-30"], [10, 20]))
    calls = []
    def download(source, task, timeout, **kwargs):
        calls.append(source)
        return frame(["2026-10-29", "2026-10-30", "2026-11-02"], [10, 10, 11])
    result = sources.run_update(configuration(tmp_path), cache=cache, codes=["600001.SH"],
                                now=datetime(2026, 11, 2, 18), download=download)
    assert calls == ["tencent"]
    assert result["written_rows"] == 0
    assert "复权基准不一致" in result["source_results"][0]["reason"]


def test_universe_uses_fresh_independent_market_files_and_preserves_gaps(tmp_path):
    import json
    folder = tmp_path / "reference"
    folder.mkdir()
    (folder / "active_universe_BJ.json").write_text(json.dumps({
        "status": "success", "as_of": "2026-11-02", "codes": ["920002.BJ"], "count": 1}))
    (folder / "active_universe_SZ.json").write_text(json.dumps({
        "status": "success", "as_of": "2026-01-01", "codes": ["000001.SZ"], "count": 1}))
    config = configuration(tmp_path)
    config["universe"]["markets"] = ["SH", "SZ", "BJ"]
    codes, info = sources._reference_universe(config, tmp_path, "2026-11-02")
    assert codes == ["920002.BJ"]
    assert info["coverage_gaps"] == ["SH", "SZ"]


def test_old_stock_basic_fallback_is_read_only_and_preserves_market(tmp_path):
    import sqlite3
    with sqlite3.connect(tmp_path / "stock_basic.db") as con:
        con.execute("CREATE TABLE stock_basic(code TEXT,status TEXT)")
        con.executemany("INSERT INTO stock_basic VALUES(?,?)", [("600001.SH", "1"), ("600002.SH", "0")])
    assert sources._read_universe(tmp_path) == ["600001.SH"]


def test_current_directory_covers_previous_close_and_excludes_new_listing(tmp_path):
    import json
    directory = tmp_path / "reference"
    directory.mkdir()
    payload = {"status": "success", "as_of": "2026-11-04", "count": 2,
               "codes": ["600001.SH", "600002.SH"],
               "stocks": [{"std_code": "600001.SH", "listed_date": "2000-01-01"},
                          {"std_code": "600002.SH", "listed_date": "2026-11-04"}]}
    (directory / "active_universe_SH.json").write_text(json.dumps(payload))
    config = configuration(tmp_path)
    config["universe"]["markets"] = ["SH"]
    codes, info = sources._reference_universe(config, tmp_path, "2026-11-03", datetime(2026, 11, 4, 9))
    assert codes == ["600001.SH"]
    assert info["verified_markets"] == ["SH"]
    assert info["excluded_not_yet_listed"] == {"SH": 1}
    assert info["scope"] == "current_operational_directory_not_historical_census"
    assert sources._reference_universe(config, tmp_path, "2021-01-01", datetime(2026, 11, 4))[0] == []


@pytest.mark.parametrize("stocks", [None, [], [{"std_code": "600001.SH", "listed_date": None}]])
def test_newer_directory_requires_exact_listing_dates(tmp_path, stocks):
    import json
    directory = tmp_path / "reference"
    directory.mkdir()
    payload = {"status": "success", "as_of": "2026-11-04", "count": 1, "codes": ["600001.SH"]}
    if stocks is not None:
        payload["stocks"] = stocks
    (directory / "active_universe_SH.json").write_text(json.dumps(payload))
    config = configuration(tmp_path)
    config["universe"]["markets"] = ["SH"]
    codes, info = sources._reference_universe(config, tmp_path, "2026-11-03", datetime(2026, 11, 4))
    assert codes == []
    assert info["coverage_gaps"] == ["SH"]


def test_fallback_delisted_filter_uses_real_event_date_and_source(tmp_path):
    import csv
    path = tmp_path / "delisted_list.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["std_code", "market", "终止上市日期", "source", "source_url"])
        writer.writeheader()
        writer.writerows([
            {"std_code": "601059.SH", "market": "SH", "终止上市日期": "2026-10-19", "source": "sse_terminated", "source_url": "https://www.sse.com.cn/"},
            {"std_code": "601198.SH", "market": "SH", "终止上市日期": "2026-10-19", "source": "sse_terminated", "source_url": "https://www.sse.com.cn/"},
            {"std_code": "600003.SH", "market": "SH", "终止上市日期": "2026-11-04", "source": "sse_terminated", "source_url": "https://www.sse.com.cn/"},
            {"std_code": "600004.SH", "market": "SH", "终止上市日期": "2026-10-01", "source": "current_name_guess", "source_url": "https://www.sse.com.cn/"},
            {"std_code": "600005.SH", "market": "SH", "终止上市日期": "", "source": "sse_terminated", "source_url": "https://www.sse.com.cn/"},
        ])
    config = {"universe": {"delisted_event_sources": ["sse_terminated", "szse_terminated"]}}
    assert sources._known_delisted_codes(config, tmp_path, "2026-10-18") == set()
    assert sources._known_delisted_codes(config, tmp_path, "2026-10-19") == {"601059.SH", "601198.SH"}
    assert sources._known_delisted_codes(config, tmp_path, "2026-11-02") == {"601059.SH", "601198.SH"}


@pytest.mark.parametrize("use_saved_fallback", [False, True])
def test_old_and_saved_fallback_cannot_reintroduce_confirmed_delisted_stocks(tmp_path, small_coverage, monkeypatch, use_saved_fallback):
    import json
    config = configuration(tmp_path)
    cache = DailyCache(tmp_path / "bars.db")
    entries = ["601059.SH", "601198.SH", "600003.SH"]
    monkeypatch.setattr(sources, "_reference_universe", lambda *_: ([], {
        "source": "exchange_reference", "verified_markets": [], "coverage_gaps": ["SH"], "messages": []}))
    monkeypatch.setattr(sources, "_known_delisted_codes", lambda *_: {"601059.SH", "601198.SH"})
    monkeypatch.setattr(sources, "_read_universe", lambda *_: [] if use_saved_fallback else entries)
    if use_saved_fallback:
        sources._path(config["universe_file"]).write_text(json.dumps({"codes": entries}))
    downloaded = []
    def download(source, task, timeout, **kwargs):
        downloaded.append(kwargs["code"])
        return frame(["2026-11-02"], [10])
    result = sources.run_update(config, cache=cache, now=datetime(2026, 11, 2, 18), download=download)
    assert downloaded == ["600003.SH"]
    assert result["universe"]["excluded_delisted_fallback"] == ["601059.SH", "601198.SH"]
    assert result["universe_coverage_gaps"] == ["SH"]
    assert result["status"] == "partial"


def test_stopped_update_is_not_displayed_as_running(tmp_path, monkeypatch):
    import json
    config = configuration(tmp_path)
    sources._path(config["report_file"]).write_text(json.dumps({"status": "running", "attempted": 10}))
    monkeypatch.setattr(sources, "BASE", tmp_path)
    result = sources.read_update_status(config)
    assert result["status"] == "interrupted"
    assert result["attempted"] == 10


def test_blacklisted_source_stops_immediately_and_remembers_cooldown(tmp_path, small_coverage):
    cache = DailyCache(tmp_path / "bars.db")
    config = configuration(tmp_path)
    config.update(order=["baostock", "tencent"], parallel_workers=4)
    calls = []
    def download(source, task, timeout, **kwargs):
        calls.append(source)
        if source == "baostock":
            raise RuntimeError("Baostock 登录失败: 黑名单用户")
        return frame(["2026-11-02"], [10])
    kwargs = dict(config=config, cache=cache, now=datetime(2026, 11, 2, 18), download=download)
    result = sources.run_update(codes=[f"60000{i}.SH" for i in range(1, 6)], **kwargs)
    assert calls.count("baostock") == 1
    assert result["source_health"]["baostock"]["circuit_open"]
    assert result["remaining_count"] == 0
    sources.run_update(codes=["600006.SH"], **kwargs)
    assert calls.count("baostock") == 1


def test_current_symbols_do_not_reload_all_historical_bars(tmp_path, small_coverage, monkeypatch):
    cache = DailyCache(tmp_path / "bars.db")
    cache.put_daily("600001.SH", frame(["2026-11-02"], [10]))
    monkeypatch.setattr(cache, "get_daily", lambda *args, **kwargs: pytest.fail("already current symbol reloaded history"))
    result = sources.run_update(configuration(tmp_path), cache=cache, codes=["600001.SH"],
                                now=datetime(2026, 11, 2, 18), download=lambda *args, **kwargs: pytest.fail("network called"))
    assert result["attempted"] == 0
    assert result["status"] == "success"
