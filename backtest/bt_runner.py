# -*- coding: utf-8 -*-
"""动态回测运行器（2026-08-14 用户：回测做成动态，按参数即时跑 + 前端 SVG 渲染）

提供 run_backtest(strategy, topn, stocks, start, end) → 指标 + 净值序列，
供 /api/live/backtest_run 调用（因子页「回测」Tab 动态跑）。

策略目录（config/strategies.yaml及.example，前端API动态读取）：
  tech3      技术三因子（rps_120 反转 + lowvol_60 反转 + near_high_250 正向）· 月频
  script1    大市值三因子（营收增长率 + 市值 + Beta，高增长大市值高Beta）· 月频
  turn_low   低换手防御（20 日均换手截面最低 top20%，40 交易日调仓）· 防守主方案
  factor_all 因子全量回测（外包因子池技术面因子逐个 top10% → 归档）· 批处理

性能：价格面板 + 财务/市值数据按 key 缓存，重复跑不重载（首次 ~5-15s → 后续 ~1-2s）。
"""
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from data.cache import CACHE_DIR, DailyCache
from backtest.core import period_backtest

CACHE = str(CACHE_DIR)   # ★统一用 data/cache.py 的缓存目录解析（env > params.yaml > 默认 data/cache），跨平台
# 缓存（动态回测重复跑用）
_PANEL = {"key": None, "closes": None}
_FIN = None
_MV = None
_FIN_KEY = None
_MV_KEY = None
_FIN_AUDIT = None

def list_strategies() -> dict:
    """配置是策略目录唯一来源；兼容旧 extra 扩展。"""
    from data.config import load_config
    cfg = load_config("strategies", strict=True)
    registry = {**(cfg.get("strategies") or {}), **(cfg.get("extra") or {})}
    return {str(k): {**v, "id": str(k)} for k, v in registry.items() if isinstance(v, dict)}


def _compose_score(closes, factor_list, universe=None):
    """声明式因子组合评分：factor_list=[{name, sign}] → 各因子方向化 rank 均值（score 越大越好）"""
    from factors.factor_engine import FACTOR_FUNCS
    if not factor_list:
        raise ValueError("策略未配置有效因子")
    s = pd.DataFrame(0.0, index=closes.index, columns=closes.columns)
    for f in factor_list:
        name = f.get("name")
        sign = float(f.get("sign", 1))
        fn = FACTOR_FUNCS.get(name)
        if not fn:
            raise ValueError("未知因子: " + str(name))
        raw = fn(closes.astype(float)) * sign
        s = s + (raw.where(universe) if universe is not None else raw).rank(axis=1, pct=True)
    return s / max(len(factor_list or []), 1)


def _data_version(name):
    db = Path(CACHE) / name
    return tuple((str(p), p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else (str(p), None, None)
                 for p in (db, Path(str(db) + "-wal")))


def _q(sql, db, params=()):
    from data.config import load_config
    timeout = float((load_config('params').get('data') or {}).get('sqlite_read_timeout_s', 60))
    con = sqlite3.connect(Path(db).resolve().as_uri() + '?mode=ro', uri=True, timeout=timeout)
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def _load_pool(stocks, full_market=False, start=None, end=None):
    """只获取读取面板所需代码并集；历史准入/市值排名在每个信号时点计算。

    不使用回测结束后的存续、总行数或当前市值筛选代码。
    """
    return [r[0] for r in _q(
        "SELECT DISTINCT code FROM daily_bar WHERE adjust='qfq' AND date>=? AND date<=? "
        "AND code NOT LIKE 'sh.%' AND code NOT LIKE 'sz.%' ORDER BY code",
        f"{CACHE}/bars.db", (start, end))]


def _load_prices(codes, start, end):
    """只读加载，保留缺失和停牌状态；禁止ffill合成可成交行情。"""
    cache = DailyCache(read_only=True)
    from data.bar_quality import invalid_ohlc_mask, tradable_bar_mask
    fields = ["close", "open", "high", "low", "volume", "preclose", "is_st", "turn", "amount", "pct_chg"]
    batch = cache.get_daily_batch(codes, start=start, end=end, adjust="qfq", fields=fields)
    if not batch:
        raise ValueError("指定窗口没有本地行情")
    frames = {}
    for code, raw in batch.items():
        frame = raw.copy()
        frame["tradable"] = tradable_bar_mask(frame)
        frame["quarantined"] = invalid_ohlc_mask(frame)
        # 已互证停牌可保留有效收盘估值；未确认异常OHLC不进入因子或账本价格。
        frame.loc[frame["quarantined"], ["open", "high", "low", "close"]] = np.nan
        frames[code] = frame.set_index("date").sort_index()
    calendar = sorted({d for frame in frames.values() for d in frame.index})
    return {field: pd.DataFrame({c: f[field].reindex(calendar) for c, f in frames.items()})
            for field in [*fields, "tradable", "quarantined"]}


def _get_panel(stocks, start, end, full_market=False):
    from data.config import load_config
    days = int(load_config("backtest", strict=True)["execution"]["warmup_calendar_days"])
    load_start = (pd.Timestamp(start) - pd.Timedelta(days=days)).strftime("%Y-%m-%d")
    key = (str(CACHE), load_start, end, _data_version("bars.db"))
    if _PANEL["key"] != key:
        codes = _load_pool(stocks, full_market, start=load_start, end=end)
        data = _load_prices(codes, load_start, end)
        _PANEL.update(key=key, data=data)
    return _PANEL["data"]


def _universe_mask(panel, stocks, full_market=False):
    """时点股票池：仅用截至当天已观察历史和上月以前的市值快照。"""
    from data.config import load_config
    minimum = int(load_config("backtest", strict=True)["execution"]["min_listing_sessions"])
    close = panel["close"]
    valid = panel.get("tradable", close.gt(0) & panel["volume"].gt(0)).fillna(False)
    mask = (valid.cumsum() >= minimum) & valid
    if full_market:
        return mask
    mv = _load_mv()
    if mv.empty:
        raise ValueError("市值池缺少历史市值；请先获取本地PIT市值数据")
    # hist_mv只有月份、没有snapshot_date，因此严格滞后一个月使用。
    result = pd.DataFrame(False, index=close.index, columns=close.columns)
    for month in close.index.astype(str).str[:7].unique():
        past = mv.index[mv.index.astype(str) < month]
        if not len(past):
            continue
        row = mv.loc[past[-1]].reindex(close.columns)
        days = close.index[close.index.astype(str).str[:7] == month]
        for day in days:
            available = row.where(mask.loc[day]).dropna().nlargest(stocks).index
            result.loc[day, available] = True
    return result


def _load_fin(start=None, end=None):
    global _FIN, _FIN_KEY, _FIN_AUDIT
    version = (_data_version("finance_ts.db"), start, end)
    if _FIN is None or _FIN_KEY != version:
        from data.fetch_financial_pit import read_financials
        rows, audit = read_financials(CACHE, start, end)
        fin = pd.DataFrame(rows, columns=["code", "end_date", "ann_date", "total_revenue", "n_income"])
        fin["code6"] = fin["code"].str[:6]
        fin["end"] = pd.to_datetime(fin["end_date"], errors="coerce")
        fin["ann"] = pd.to_datetime(fin["ann_date"], errors="coerce")
        revenue = pd.to_numeric(fin["total_revenue"], errors="coerce")
        if (fin["end"].isna() | fin["ann"].isna() | (fin["ann"] <= fin["end"])
                | ~np.isfinite(revenue)).any():
            raise ValueError("PIT财报存在缺失/伪公告日期或无效营收，禁止生成收益")
        fin["total_revenue"] = revenue
        fin = fin.sort_values(["code6", "end"])
        _FIN = fin
        _FIN_AUDIT = audit
        _FIN_KEY = version
    return _FIN


def _load_mv():
    global _MV, _MV_KEY
    version = _data_version("hist_mv.db")
    if _MV is None or _MV_KEY != version:
        rows = _q("SELECT month, code, circ_mv FROM hist_mv ORDER BY month", f"{CACHE}/hist_mv.db")
        _MV = pd.DataFrame(rows, columns=["month", "code", "circ_mv"]).pivot_table(
            index="month", columns="code", values="circ_mv").sort_index()
        _MV_KEY = version
    return _MV


def _compute_beta(closes, window=60):
    ret = closes.pct_change(fill_method=None)
    mkt = ret.mean(axis=1)
    rm = ret.rolling(window).mean()
    mm = mkt.rolling(window).mean()
    cov = (ret.sub(rm, axis=0).mul((mkt - mm), axis=0)).rolling(window).mean()
    var = (mkt - mm).pow(2).rolling(window).mean()
    return cov.div(var.replace(0, np.nan), axis=0)


def _tech3_score(closes, universe=None):
    return _compose_score(closes, list_strategies()["tech3"]["factor_list"], universe)


def _script1_score(closes, universe=None, financials=None):
    """脚本1 三因子（营收增长率 + 市值 + Beta）：只算月末，返回 rank 越大越好"""
    beta = _compute_beta(closes)
    # The runner passes the exact window-validated input. Reloading without a
    # window can select another source and discard complete-period evidence.
    fin = financials if financials is not None else _load_fin()
    mdf = _load_mv()
    codes6 = [c.split(".")[0] for c in closes.columns]
    score = pd.DataFrame(np.nan, index=closes.index, columns=closes.columns)
    ym = closes.index.astype(str).str[:7]
    month_ends = pd.Series(closes.index).groupby(ym).max().tolist()
    coverage = []
    for me in month_ends:
        pos = closes.index.get_loc(me)
        if pos < 60:
            continue
        me_dt = pd.to_datetime(me)
        b = beta.iloc[pos].dropna()
        known = fin[fin["ann"] <= me_dt].sort_values("ann").drop_duplicates(["code6", "end"], keep="last")
        past_revenues = {(r.code6, r.end): r.total_revenue for r in known.itertuples()}
        latest = known.sort_values("end").groupby("code6").tail(1)
        rmap = {}
        for row in latest.itertuples():
            previous = past_revenues.get((row.code6, row.end - pd.DateOffset(years=1)))
            if previous is not None and pd.notna(previous) and previous > 0:
                rmap[row.code6] = row.total_revenue / previous - 1
        past = mdf.index[mdf.index.astype(str) < me_dt.strftime("%Y-%m")]
        mcap = mdf.loc[past[-1]].dropna() if len(past) else pd.Series(dtype=float)
        common = [c for c in closes.columns if c in b.index
                  and (universe is None or bool(universe.loc[me, c]))]
        rev_s = pd.Series({c: rmap.get(c6, np.nan) for c, c6 in zip(closes.columns, codes6)})
        rr = rev_s[common].rank(ascending=False, method="min")
        cr = pd.Series({c: mcap.get(c, np.nan) for c in common}).rank(ascending=False, method="min")
        br = b[common].rank(ascending=False, method="min")
        score.loc[me, common] = -((rr + cr + br) / 3)   # 负号 → rank 越大越好
        coverage.append({"signal_date": str(me)[:10], "eligible_securities": len(common),
                         "scored_securities": int(score.loc[me].notna().sum()),
                         "known_report_versions": len(known)})
    score.attrs["financial_coverage"] = coverage
    return score


def _turn_low_score(closes, turns=None):
    """2019+有效换手率窗口；缺失/中断不补为分数，也不延用陈旧信号。"""
    if turns is None:
        raise ValueError("缺少换手率面板")
    t = turns.reindex(index=closes.index, columns=closes.columns).where(lambda x: x >= 0)
    from data.config import load_config
    boundary = load_config("backtest", strict=True)["acceptance"]["turnover_start"]
    t.loc[t.index.astype(str).str[:10] < boundary] = np.nan
    return -t.rolling(20, min_periods=20).mean().rank(axis=1, pct=True)


def run_backtest(strategy="tech3", topn=5, stocks=300, start="2021-01-01", end="2025-12-31"):
    """运行回测 → {metrics, dates, nav, bench_nav, params, elapsed_s}。
    ★每次运行自动存档：历史 JSON（时间戳）+ 当前最新（latest_{key}，同参数覆盖）。
    ★2026-08-16：按配置策略目录分发（tech3/script1/turn_low 即时；factor_all 批处理）。"""
    from backtest.bt_report import archive, compute_metrics, save_latest
    from data.config import load_config
    from backtest.bt_report import evaluate_acceptance
    registry = list_strategies()
    if strategy not in registry:
        raise ValueError("未知策略: " + str(strategy))
    meta = registry[strategy]
    bt_cfg = load_config("backtest", strict=True)
    start, end = pd.Timestamp(start).strftime("%Y-%m-%d"), pd.Timestamp(end).strftime("%Y-%m-%d")
    if start > end:
        raise ValueError("开始日期不能晚于结束日期")
    if not isinstance(stocks, int) or stocks < 1:
        raise ValueError("股票池大小必须为正整数")

    # ── factor_all：批处理（调用 backtest_all_factors.main，结果已归档到 output/backtest_archive/）──
    if strategy == "factor_all":
        t0 = time.time()
        py = sys.executable
        try:
            subprocess.run([py, str(BASE / "backtest" / "backtest_all_factors.py"), "--start", start, "--end", end],
                           cwd=str(BASE), timeout=600, check=True)
            return {
                "metrics": {"annual_return": None, "sharpe": None, "max_drawdown": None, "n_days": 0},
                "params": {"strategy": strategy, "topn": topn, "stocks": stocks, "start": start, "end": end},
                "elapsed_s": round(time.time() - t0, 2),
                "archived": True, "batch": True,
                "note": "因子全量回测已完成，结果见下方「历史归档」（category=因子）",
            }
        except subprocess.CalledProcessError as exc:
            return {"ok": False, "error": "因子全量回测失败", "exit_code": exc.returncode}
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "因子全量回测超时（>10 分钟）", "params": {"strategy": strategy}}

    t0 = time.time()
    # ★turn_low 用全市场池（低换手 top20% 需全截面），其余策略用 topN 大市值池
    is_turn_low = (meta.get("scorer") == "turn_low" or meta.get("factors") == ["turn_20d"])
    if is_turn_low and start < bt_cfg["acceptance"]["turnover_start"]:
        raise ValueError("2019年前换手率缺失，禁止换手类回测结论")
    if strategy == "script1" or meta.get("scorer") == "script1":
        try:
            financials = _load_fin(start, end)
        except (sqlite3.Error, OSError) as exc:
            raise ValueError("PIT财报输入不可用（finance_ts.db/financials_ts）：" + str(exc)) from exc
        if financials.empty:
            raise ValueError("PIT财报输入为空，禁止生成大市值三因子收益")
    panel = _get_panel(stocks, start, end, full_market=is_turn_low)
    closes, opens, highs = panel["close"], panel["open"], panel["high"]
    pool_mask = _universe_mask(panel, stocks, full_market=is_turn_low)
    factor_closes = closes.where(panel["tradable"].fillna(False))
    # ★动态化：外部策略评分分发（factor_list 声明式组合 / scorer 内置函数 / 内置策略）
    if meta.get("factor_list"):
        score = _compose_score(factor_closes, meta["factor_list"], pool_mask)
    elif meta.get("scorer") == "script1":
        score = _script1_score(factor_closes, pool_mask, financials=financials)
    elif is_turn_low:
        score = _turn_low_score(closes, panel["turn"])
    elif strategy == "script1":
        score = _script1_score(factor_closes, pool_mask, financials=financials)
    elif meta.get("scorer") == "tech3":
        score = _tech3_score(factor_closes, pool_mask)
    else:
        raise ValueError("策略未配置受支持评分器")
    # 截面排名必须在时点股票池内重算，避免池外未来上市公司影响排名。
    if is_turn_low:
        raw_turn = panel["turn"].where(pool_mask).where(panel["turn"] >= 0)
        raw_turn.loc[raw_turn.index.astype(str).str[:10] < bt_cfg["acceptance"]["turnover_start"]] = np.nan
        score = -raw_turn.rolling(20, min_periods=20).mean().where(pool_mask).rank(axis=1, pct=True)
    financial_coverage = score.attrs.get("financial_coverage")
    if financial_coverage is not None:
        financial_coverage = [row for row in financial_coverage if start <= row["signal_date"] <= end]
        missing_signals = [row["signal_date"] for row in financial_coverage if row["scored_securities"] < topn]
        if not financial_coverage or missing_signals:
            raise ValueError("PIT财报时点可评分股票不足，禁止该窗口收益：" + ','.join(missing_signals))
    score = score.where(pool_mask)
    top_pct = float(meta["top_pct"]) if is_turn_low else None
    ret = period_backtest(closes, opens, highs, score, topn, rebalance=meta.get("rebalance", "M"),
                          top_pct=top_pct, lows=panel["low"], volumes=panel["volume"],
                          precloses=panel["preclose"], is_st=panel["is_st"], start=start)
    execution_diagnostics = ret.attrs.get("execution", {})
    if financial_coverage is not None:
        execution_diagnostics.setdefault("warnings", []).extend((_FIN_AUDIT or {}).get("limitations", []))
    ret = ret.loc[ret.index.astype(str) >= start]
    if ret.empty:
        raise ValueError("请求窗口没有可用交易日")
    bench = closes.pct_change(fill_method=None).where(pool_mask).mean(axis=1).loc[ret.index]
    bench = bench.fillna(0)  # 全截面不可估值时保持基准现金，不合成个股可成交价格。
    nav = (1 + ret).cumprod()
    bench_nav = (1 + bench).cumprod()
    metrics = compute_metrics(ret)
    bench_metrics = compute_metrics(bench)
    excess_nav = (nav / bench_nav)   # 超额净值（策略相对基准）
    excess_annual = metrics.get("annual_return", 0) - bench_metrics.get("annual_return", 0)

    # 归档（每次运行都存档；latest 覆盖旧值，历史时间戳保留）
    n_stocks = int(pool_mask.loc[ret.index].any(axis=0).sum())
    key = f"{strategy}_t{topn}_s{n_stocks}_{start}_{end}".replace("-", "")
    title = f"{meta['name']}Top{topn}"
    category = meta["category"]
    from backtest.provenance import build_provenance, coverage_summary
    provenance = build_provenance(panel, meta,
                                  market_caps=None if is_turn_low else _load_mv().loc[lambda x: x.index.astype(str) < end[:7]],
                                  financials=_FIN if (strategy == "script1" or meta.get("scorer") == "script1") else None)
    coverage = coverage_summary(panel, start, end, cache_dir=CACHE)
    coverage['requires_turnover'] = is_turn_low
    if financial_coverage is not None:
        coverage["financials"] = {**(_FIN_AUDIT or {}), "by_signal": financial_coverage}
    acceptance = evaluate_acceptance(ret, metrics=metrics, execution=execution_diagnostics, coverage=coverage)
    verdict = acceptance["verdict"]
    pfull = {"name": title, "strategy": strategy, "topn": topn, "stocks": n_stocks,
             "start": start, "end": end, "acceptance": acceptance,
             "execution": execution_diagnostics, "provenance": provenance, "coverage": coverage,
             "actual_start": str(ret.index[0])[:10] if len(ret) else None,
             "actual_end": str(ret.index[-1])[:10] if len(ret) else None}
    run_fingerprint = provenance["data_sha256"][:12] + "_" + provenance["model_sha256"][:12]
    key += "_" + run_fingerprint
    slug = f"{strategy}_t{topn}_s{n_stocks}_" + run_fingerprint
    archived = archive(ret, params=pfull, benchmark=bench, name=slug, category=category,
            factors=meta.get("factors", []), verdict=verdict, save_html=False)   # 历史（JSON，轻量）
    save_latest(key, ret, params=pfull, benchmark=bench, category=category,
                factors=meta.get("factors", []), verdict=verdict)                 # 当前最新（覆盖）

    return {
        "metrics": metrics,
        "acceptance": acceptance, "verdict": verdict,
        "execution": execution_diagnostics, "provenance": provenance, "coverage": coverage,
        "bench_metrics": {"annual_return": bench_metrics["annual_return"],
                          "sharpe": bench_metrics["sharpe"],
                          "max_drawdown": bench_metrics["max_drawdown"]},
        "excess_annual": excess_annual,
        "dates": [str(d)[:10] for d in nav.index],
        "nav": [round(float(v), 4) if pd.notna(v) else None for v in nav.values],
        "bench_nav": [round(float(v), 4) for v in bench_nav.values],
        "excess_nav": [round(float(v), 4) if pd.notna(v) else None for v in excess_nav.values],
        "params": {"strategy": strategy, "topn": topn, "stocks": n_stocks,
                   "start": start, "end": end, "acceptance": acceptance,
             "execution": execution_diagnostics, "provenance": provenance, "coverage": coverage,
             "actual_start": str(ret.index[0])[:10] if len(ret) else None,
             "actual_end": str(ret.index[-1])[:10] if len(ret) else None},
        "elapsed_s": round(time.time() - t0, 2),
        "archived": True, "key": key, "archive": archived,
    }


if __name__ == "__main__":
    r = run_backtest("tech3", 5, 300)
    m = r["metrics"]
    print(f"tech3: 年化 {m['annual_return']:.1%} 回撤 {m['max_drawdown']:.1%} 夏普 {m['sharpe']:.2f} "
          f"耗时 {r['elapsed_s']}s 样本 {m['n_days']} 天")
    r2 = run_backtest("script1", 5, 300)
    m2 = r2["metrics"]
    print(f"script1: 年化 {m2['annual_return']:.1%} 回撤 {m2['max_drawdown']:.1%} 夏普 {m2['sharpe']:.2f} "
          f"耗时 {r2['elapsed_s']}s")
