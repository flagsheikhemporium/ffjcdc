# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Read services extracted from the API facade.

The explicit ``api`` argument supplies shared artifact readers, other domain
services and runtime caches. Imports stay acyclic and services can be tested
without opening databases or starting HTTP servers.
"""
import glob
import json
import os
import sys
import time
import math
from datetime import datetime, timezone
from pathlib import Path

def live_forward(api, force: bool = False) -> dict:
    """Read the published forward pool without updating business artifacts."""
    now = time.time()
    ver = api._bars_version()
    if not force and api._fwd_cache["data"] is not None \
            and api._fwd_cache.get("ver") == ver \
            and now - api._fwd_cache["ts"] < 3600:
        return api._fwd_cache["data"]
    try:
        from factors.opportunities.pitch_track import summary
        pool = api._read("pitch_track_pool_*.json")
        s = summary(pool)
    except Exception as e:
        api._record_failure('portfolios.live_forward', e)
        return {"ok": False, "error": str(e)[:120]}
    # 数据源状态（仅在重算时查一次——★#102 双库合并探测最新交易日）
    # ★2026-08-13 #218：改用 DailyCache.latest_trade_date()（≥4000 只完整性门槛，
    #   残缺占位日回退上一完整日）——原裸 MAX(date) 会虚标 08-12（183 只 baostock 残缺）
    mx = None
    try:
        import sys as _sp4
        if str(api.BASE) not in _sp4.path:
            _sp4.path.insert(0, str(api.BASE))
        from data.cache import DailyCache
        mx = DailyCache(read_only=True).latest_trade_date()
    except Exception as _source_error:
        api._record_failure('portfolios.live_forward', _source_error)
        mx = None
    if not mx:
        mx = None
        try:
            import sqlite3 as _sq2
            from pathlib import Path as _P3
            for _p in [str(api.CACHE_DIR / "bars.db")]:
                try:
                    con = _sq2.connect(_P3(_p).as_uri() + "?mode=ro",
                                       uri=True, timeout=3)
                    _m = con.execute("SELECT MAX(date) FROM daily_bar").fetchone()[0]
                    con.close()
                    if _m and (_m > (mx or "")):
                        mx = _m
                except Exception as _source_error:
                    api._record_failure('portfolios.live_forward', _source_error)
                    continue
        except Exception as _source_error:
            api._record_failure('portfolios.live_forward', _source_error)
            pass
    out = {
        "ok": True,
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "pool_ts": pool.get("ts", ""),
        "n_entries": len(pool.get("entries", [])),
        "entries": pool.get("entries", []),
        "summary": s,
        "bars_latest": mx,
        "note": f"数据源（bars.db）最新 {mx}；下一交易日收盘后 T+1 自动填充" if mx else "",
    }
    api._fwd_cache.update({"ts": now, "data": out, "ver": ver})
    return out


def live_watch(api) -> dict:
    """观察池三层（output/pool_layers_*.json 最新，★U1-3 固定名被锁改 glob）
    ★2026-08-12 百轮#103：decision 层加 down_type 降权标记（实盘裁决体系落池）"""
    d = api._read("pool_layers_*.json", "output")
    # 降权类型标记（按 otype 匹配 down_warn label）
    try:
        _dwl = {x["label"] for x in ((api.live_validation().get("diagnosis") or {}).get("down_warn") or [])}
        for _layer in ("watch", "candidate", "decision"):
            for it in d.get(_layer, []):
                _otn = it.get("otype_name") or it.get("otype") or ""
                it["down_type"] = _otn if _otn in _dwl else None
    except Exception as _source_error:
        api._record_failure('portfolios.live_watch', _source_error)
        pass
    return {
        "ok": True,
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "date": d.get("date", ""),
        "capital": d.get("capital", ""),
        "regime_cash": d.get("regime_cash", ""),
        "n_watch": len(d.get("watch", [])), "n_candidate": len(d.get("candidate", [])),
        "n_decision": len(d.get("decision", [])),
        "watch": d.get("watch", []), "candidate": d.get("candidate", []),
        "decision": d.get("decision", []),
        "rules": d.get("rules", {}),
    }


def live_holdings(api) -> dict:
    """持有池聚合：组合风控 + 模拟盘双轨 + 今日清单 + 真实持仓 + ★止盈状态（2026-08-11 百轮#4）"""
    pr = api._read("position_risk_*.json", "report")   # ★2026-08-11 百轮#11 时间戳版 glob（固定名被锁）
    st = api._read("sim_tracks*.json")   # ★#357 时间戳 glob（固定名 sim_tracks.json 是 08-09 旧文件，读它=3 天滞后）
    ds = api._read("daily_signal_*.json", "output")   # ★2026-08-10 时间戳版 glob
    tp = api._read("take_profit_signals_*.json")      # ★2026-08-11 止盈引擎（持仓止盈状态）
    sa = api._read("stop_alerts_*.json")              # ★2026-08-11 止损预警（池级监测）
    pf = {}
    try:
        import sys as _s
        if str(api.BASE) not in _s.path:
            _s.path.insert(0, str(api.BASE))
        from strategy.portfolio import _load
        pf = _load()
    except Exception as _source_error:
        api._record_failure('portfolios.live_holdings', _source_error)
        pass
    # ★止盈状态挂到持仓条目（按 code 匹配）
    tp_map = {}
    if tp and isinstance(tp.get("positions"), list):
        for _s2 in tp["positions"]:
            tp_map[_s2.get("code")] = _s2
    for _p in pf.get("positions", []):
        _t = tp_map.get(_p.get("code"))
        if _t:
            _p["take_profit"] = _t
    # ★2026-08-12 百轮后#116：持仓降权类型标注（#104 复盘发现 3/4 持仓属降权提示类型——
    #   持仓页显示"所持类型降权观察中"，提醒持有者理解类型状态；降权针对新审批从严）
    try:
        _vt = api.live_validation().get("diagnosis") or {}
        _type_map = {t.get("otype"): t for t in _vt.get("by_type") or []}
        _down_set = {t.get("otype") for t in _vt.get("by_type") or [] if t.get("action") == "降权提示"}
        # 远期池补 otype（tech 线持仓 portfolio 可能无类型字段）
        _pool_map = {}
        _pool0 = api._read("pitch_track_pool_*.json", "logs")
        if _pool0:
            for _e in _pool0.get("entries", []):
                if _e.get("code") and _e.get("otype"):
                    _pool_map[_e["code"]] = _e["otype"]
        for _p in pf.get("positions", []):
            _ot = _p.get("otype") or _pool_map.get(_p.get("code"))
            _p["otype"] = _ot
            _ti = _type_map.get(_ot)
            _p["otype_name"] = (_ti or {}).get("label")
            if _ot in _down_set:
                _p["down_type"] = (_ti or {}).get("label") or _ot
    except Exception as _source_error:
        api._record_failure('portfolios.live_holdings', _source_error)
        pass
    # ★2026-08-12 百轮后#119：持仓名称/行业补全（portfolio 无 name/industry 字段——
    #   stock_basic 匹配；名称缺失曾导致持仓显示为裸 code）
    try:
        import sqlite3 as _sq
        _con = _sq.connect(f"file:{api.CACHE_DIR / 'stock_basic.db'}?mode=ro", uri=True, timeout=3)
        for _p in pf.get("positions", []):
            _c = _p.get("code", "")
            if not _p.get("name") or _p["name"] == _c or not _p.get("industry"):
                _r = _con.execute("SELECT name, industry FROM stock_basic WHERE code=?", (_c,)).fetchone()
                if _r:
                    _p["name"] = _r[0] or _c
                    _p["industry"] = _r[1]
        _con.close()
    except Exception as _source_error:
        api._record_failure('portfolios.live_holdings', _source_error)
        pass
    # ★2026-08-11 百轮#38：盈亏总览（持仓有 entry_price 才能算；缺失尝试回填）
    pnl = api.portfolio_pnl()
    # ★2026-08-12 百轮后#119：行业敞口（持仓行业分布——集中度风险可视化；Pitch 候选分布对照）
    _ind_dist = {}
    try:
        import re as _re
        for _p in pf.get("positions", []):
            if _p.get("status") != "holding":
                continue
            _ind = (_p.get("industry") or "未知").strip()
            _ind = _re.sub(r"^[A-Z]\d+\s*", "", _ind) or "未知"
            _ind_dist[_ind] = _ind_dist.get(_ind, 0) + 1
    except Exception as _source_error:
        api._record_failure('portfolios.live_holdings', _source_error)
        pass
    # ★行业敞口汇总：前端 holdings.html 消费 top_industry / 占比 / flag；distribution 保留完整分布供 live_patch 对照
    _ind_expo = {"distribution": _ind_dist}
    try:
        if _ind_dist:
            _top_ind, _top_n = max(_ind_dist.items(), key=lambda kv: kv[1])
            _total = sum(_ind_dist.values())
            _ind_expo["top_industry"] = _top_ind
            _ind_expo["top_industry_pct"] = round(_top_n / _total, 4) if _total else 0.0
            _ind_expo["flag"] = "行业集中" if _top_n >= 2 else "分散良好"
    except Exception as _source_error:
        api._record_failure('portfolios.live_holdings', _source_error)
        pass
    # ★2026-08-11 百轮#40：组合绩效（净值曲线 + 回撤 + 交易统计）
    perf = api.portfolio_perf()
    # ★2026-08-12 百轮后#124：pnl 由 portfolio_pnl() 独立 _load() 原始文件（name=裸 code）——
    #   用补全后的 pf 同步修正 pnl.rows 的 name（#119 补全只作用于 pf 内存副本）
    try:
        _name_map = {_p.get("code"): (_p.get("name") or _p.get("code")) for _p in pf.get("positions", [])}
        for _r in (pnl or {}).get("rows", []):
            _n = _name_map.get(_r.get("code"))
            if _n and _n != _r.get("code"):
                _r["name"] = _n
    except Exception as _source_error:
        api._record_failure('portfolios.live_holdings', _source_error)
        pass
    # ★#354 数据流通：pnl.rows 的 last_price/ret 回填到 pf.positions——持仓卡直接用现价
    #   （原 pf 原始 JSON 无 last_price 字段，前端持仓卡"现价"永远 —，盈亏/现价不通）
    try:
        _prow = {_r.get("code"): _r for _r in (pnl or {}).get("rows", [])}
        for _p in pf.get("positions", []):
            _pr = _prow.get(_p.get("code"))
            if _pr:
                if _pr.get("last_price") is not None:
                    _p["last_price"] = _pr["last_price"]
                if _pr.get("ret") is not None:
                    _p["ret"] = _pr["ret"]
                if _pr.get("price_src"):
                    _p["price_src"] = _pr["price_src"]
                for key in ("price_asof", "price_observed_at", "price_stale"):
                    _p[key] = _pr.get(key)
    except Exception as _source_error:
        api._record_failure('portfolios.live_holdings', _source_error)
        pass
    # ★2026-08-14 持仓页超限透明：over_limit 记录（超 5 只纪律拒绝）与 holding 分离——
    #   前端 KPI 只数 holding，over_limit 单独列"超限待处理"（原混在一起显示 6/5 且无标注）
    _held = [p for p in pf.get("positions", []) if p.get("status") == "holding"]
    _over = [p for p in pf.get("positions", []) if p.get("status") == "over_limit"]
    pf["_held"] = _held
    pf["_over"] = _over
    pf["n_holding"] = len(_held)
    pf["n_over_limit"] = len(_over)
    # ★2026-08-14 效率优化：stop_alerts 全池监测（114 条）仅持仓页使用其中持仓相关几条——
    #   裁剪为持仓相关条目（前端只用这些），payload 130KB→小，且语义聚焦"我的持仓预警"
    try:
        _held_codes = {p.get("code") for p in _held}
        if isinstance(sa, dict) and isinstance(sa.get("entries"), list):
            sa = dict(sa)
            sa["entries"] = [e for e in sa["entries"] if e.get("code") in _held_codes]
    except Exception as _source_error:
        api._record_failure('portfolios.live_holdings', _source_error)
        pass
    return {
        "ok": True,
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        # ★#144 UI 联动补全：持仓页数据更新 toast（原无 date/file → 前端"数据已更新"提示失效）
        "date": (pnl or {}).get("date") or (pr or {}).get("date") or "",
        "file": (pnl or {}).get("file") or "",
        "position_risk": pr,
        "sim_tracks": st,
        "daily_signal": ds,
        "portfolio": pf,
        "pnl": pnl,           # ★2026-08-11 百轮#38 持仓盈亏总览（组合/个股）
        "industry_exposure": _ind_expo,   # ★2026-08-12 百轮后#119 行业敞口（持仓分布）
        "perf": perf,         # ★2026-08-11 百轮#40 组合绩效（净值/回撤/交易统计）
        "take_profit": tp,   # ★2026-08-11 止盈信号总览（alerts 触发列表）
        "stop_alerts": sa,   # ★2026-08-11 止损预警（池级监测 triggered/near）
    }


def _positive_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def _fresh_quote(quote, now, cfg):
    """Each provider timestamp ages independently while a snapshot is cached."""
    if not isinstance(quote, dict) or quote.get('stale') is not False or not _positive_number(quote.get('price')):
        return False
    try:
        asof = datetime.fromisoformat(quote['price_asof'].replace('Z', '+00:00'))
        if asof.tzinfo is None:
            return False
        age = (now - asof).total_seconds()
        return -float(cfg['future_tolerance_seconds']) <= age <= float(cfg['max_snapshot_age_seconds'])
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return False


def _latest_daily_quote(api, code):
    """Read the same latest close as the portfolio, preserving its date."""
    import sqlite3
    connection = sqlite3.connect((api.CACHE_DIR / "bars.db").resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
    try:
        row = connection.execute("SELECT close,date FROM daily_bar WHERE code=? ORDER BY date DESC LIMIT 1", (code,)).fetchone()
        return (row[0], row[1]) if row and _positive_number(row[0]) else (None, None)
    finally:
        connection.close()


def portfolio_pnl(api) -> dict:
    """★2026-08-11 百轮#38：持仓盈亏总览——每只持仓现价/成本/收益率/盈亏 + 组合汇总
    entry_price 缺失时保持待成交；展示接口不修改持仓"""
    import sys as _s
    if str(api.BASE) not in _s.path:
        _s.path.insert(0, str(api.BASE))
    try:
        from strategy.portfolio import _load
        pf = _load()
    except Exception as _source_error:
        api._record_failure('portfolios.portfolio_pnl', _source_error)
        return {"ok": False, "error": "portfolio 加载失败"}
    positions = [p for p in pf.get("positions", [])
                 if p.get("status") == "holding"]
    # ★2026-08-14 持仓页实时收益：盘中用新浪实时价（live_realtime 60s 缓存，0 成本），
    #   非交易时段/拉取失败自动回落日线最新收盘——解决"盘中持仓收益恒 0%（用昨日收盘 vs 昨收买入）"
    _rt = None
    try:
        _rt = api.live_realtime()
    except Exception as _source_error:
        api._record_failure('portfolios.portfolio_pnl', _source_error)
        _rt = None
    _quotes = (_rt or {}).get("quotes") if (_rt or {}).get("ok") else None
    _rt_active = (bool(_quotes) and (_rt or {}).get("market_open") is True
                  and not (_rt or {}).get("stale") and not (_rt or {}).get("refreshing")
                  and not ((_rt or {}).get("_api") or {}).get("stale"))
    _rt_cfg, _rt_now = {}, datetime.now(timezone.utc)
    if _rt_active:
        try:
            from deck.services.market import _realtime_settings
            _rt_cfg = _realtime_settings()
        except Exception as exc:
            api._record_failure('portfolios.portfolio_pnl.realtime_config', exc)
            _rt_active = False
    rows, total_cost, total_val = [], 0.0, 0.0
    cost_checks, valuation_checks = [], []
    for p in positions:
        code = p.get("code", "")
        entry = p.get("entry_price")
        # A read-only P&L view never confirms fills or repairs the portfolio.
        # Missing execution evidence remains pending and has no computed return.
        if not _positive_number(entry):
            entry = None
        # 实时价优先（盘中），否则日线最新收盘
        last = None
        _px_src, _asof, _observed = "unavailable", None, None
        if _rt_active and _quotes:
            _q = _quotes.get(code)
            if _fresh_quote(_q, _rt_now, _rt_cfg):
                last = _q["price"]
                _px_src = "realtime"
                _asof = _q["price_asof"]
                _observed = _q.get("observed_at") or (_rt or {}).get("fetched_at")
        if last is None:
            try:
                last, _asof = _latest_daily_quote(api, code)
                if last is not None:
                    _px_src = "daily"
            except Exception as exc:
                api._record_failure('portfolios.portfolio_pnl.daily', exc)
        ret = (last / entry - 1) if (entry and last) else None
        # 收益率基准：无股数 → 按 1 股等权展示（收益率即可，金额按 cost 或现值）
        cost = p.get("cost", entry) if entry else None
        if not _positive_number(cost):
            cost = None
        val = cost * (1 + ret) if (cost and ret is not None) else None
        cost_checks.append(_positive_number(cost))
        valuation_checks.append(_positive_number(cost) and _positive_number(val))
        if cost:
            total_cost += cost
        if val:
            total_val += val
        rows.append({
            "code": code, "name": p.get("name", code),
            "entry_date": p.get("entry_date"), "entry_price": entry,
            "last_price": last, "ret": ret,
            "status": p.get("status"),
            "price_src": _px_src,   # ★2026-08-14 价格来源标注（realtime/daily）
            "price_asof": _asof, "price_observed_at": _observed,
            "price_stale": _px_src != "realtime",
        })
    complete = all(valuation_checks) and (not rows or (_positive_number(total_cost) and _positive_number(total_val)))
    total_ret = (total_val / total_cost - 1) if complete and total_cost else None
    return {
        "ok": True,
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "n_holdings": len(rows),
        "total_cost": round(total_cost, 2) if all(cost_checks) and _positive_number(total_cost) else None,
        "total_value": round(total_val, 2) if complete and total_val else None,
        "valuation_complete": complete, "n_priced": sum(row["last_price"] is not None for row in rows),
        "total_ret": round(total_ret, 4) if total_ret is not None else None,
        "rows": rows,
    }


def live_pools(api) -> dict:
    """各池状态汇总（待处理面板数据源）"""
    pool = api._read("opp_pool_*.json")
    pitch = api._read("pitch_v2_*.json")
    tech = api._read("tech_pitch_*.json")
    stop = api._read("stop_alerts_*.json")
    track = api._read("pitch_track_pool_*.json")
    # ★#347 持仓止损预警：只统计真实持仓（holding）的临近/触发——远期池全量监测（monitored 86 只）
    #   不是"我的持仓预警"，门户 KPI 应显示持仓维度（机器池/自动池自动止损止盈不在此提醒，#340 精神）
    held_trig = held_near = held_n = 0
    try:
        # ★2026-08-14 口径修复：只算真实持仓（holding），排除 over_limit（超 5 只纪律拒绝非持仓）
        #   （原 positions() 含 over_limit → 门户 KPI"持仓 6"与实际 5 不符）
        from strategy.portfolio import _load as _pl
        _pos_codes = {p["code"] for p in _pl().get("positions", [])
                      if p.get("status") == "holding"}
        held_n = len(_pos_codes)
        for _e in (stop.get("entries") or []):
            if _e.get("code") in _pos_codes:
                if _e.get("status") == "TRIGGERED":
                    held_trig += 1
                elif _e.get("status") == "NEAR":
                    held_near += 1
    except Exception as _source_error:
        api._record_failure('portfolios.live_pools', _source_error)
        pass
    # ★#348 类型分布（top 3 类型 + 数量）——前端动态显示，不写死"价值/重估/质量"这类文字
    def _otype_dist(items, key="otype"):
        from collections import Counter
        c = Counter()
        for it in items:
            ot = it.get(key) or it.get("otype_name") or ""
            if ot:
                c[ot] += 1
        return [{"otype": k, "n": v} for k, v in c.most_common(3)]
    return {
        "ok": True,
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "opp_pool": {"n": len(pool.get("opportunities", [])), "date": pool.get("date", "")},
        "pitch": {"n": len(pitch.get("pitch", [])), "date": pitch.get("date", ""),
                  "types": _otype_dist(pitch.get("pitch", []))},
        "tech_pitch": {"n": len(tech.get("entries", [])), "new": len(tech.get("new_codes", [])),
                       "date": tech.get("pool_date", ""),
                       "types": _otype_dist(tech.get("entries", []), key="otype")},
        "stop_alerts": {"triggered": stop.get("triggered", 0), "near": stop.get("near", 0),
                        "monitored": stop.get("monitored", 0), "ts": stop.get("ts", ""),
                        "held_triggered": held_trig, "held_near": held_near, "held_n": held_n},
        "forward_track": {"n": len(track.get("entries", [])), "ts": track.get("ts", "")},
    }


def live_pool(api) -> dict:
    """★2026-08-10 池子总览聚合（UI 合并设计：观察池+机会池+科技池一页 tab 切换）"""
    return {"ok": True, "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "opp": api.live_opp(), "watch": api.live_watch(), "tech": api.live_tech()}


def live_funnel(api) -> dict:
    """★2026-08-11 百轮#42：决策漏斗——机会池 → Pitch 候选 → 已审批（"为什么只推这几个"）
    ★百轮#71 升级：加淘汰原因统计（分数未达门槛 vs 达标但名额/子分类受限）+ Pitch 类型分布"""
    import glob as _g
    import os as _os
    from pathlib import Path as _P
    from collections import Counter as _Cnt
    def _latest(pat, sub):
        return api._latest_file(pat, sub)

    opp_n, pitch_n, tech_n, approved_n = 0, 0, 0, 0
    opp_date = None
    elim, pitch_types = None, []
    _opp = _latest("opp_pool_*.json", "logs")
    if _opp:
        try:
            od = api._read_path(_opp)
            ops = od.get("opportunities", [])
            opp_n = len(ops)
            pitch_list = od.get("pitch", [])
            pitch_n = len(pitch_list)
            opp_date = od.get("date")
            # ★#71 淘汰原因统计：未进 Pitch 的 = 分数未达门槛 or 达标但同类名额/子分类受限
            pitch_codes = {p.get("code") for p in pitch_list}
            n_gate, n_quota = 0, 0
            for o in ops:
                if o.get("code") in pitch_codes:
                    continue
                if (o.get("score") or 0) < (o.get("pitch_gate") or 70):
                    n_gate += 1
                else:
                    n_quota += 1
            elim = {"n_gate": n_gate, "n_quota": n_quota,
                    "gate_desc": "分数未达门槛(≥70 全局/≥80 同类)",
                    "quota_desc": "达标但同类型名额满(每类≤5)/子分类上限"}
            _tc = _Cnt((p.get("otype_name") or p.get("otype") or "?") for p in pitch_list)
            pitch_types = [{"name": k, "n": v} for k, v in _tc.most_common()]
        except Exception as _source_error:
            api._record_failure('portfolios.live_funnel', _source_error)
            pass
    _tp = _latest("tech_pitch_*.json", "logs")
    if _tp:
        try:
            tech_n = len(api._read_path(_tp).get("entries", []))
        except Exception as _source_error:
            api._record_failure('portfolios.live_funnel', _source_error)
            pass
    pitch_total = pitch_n + tech_n
    # ★2026-08-15 全流程漏斗扩展（说明页动态决策流）：源头 → 硬过滤 → 机会池 → Pitch → 待审批 → 持仓 → 远期池
    #   1) 源头：bars.db 全市场行数（qfq）
    bars_rows = None
    try:
        import sqlite3 as _sq
        _c = _sq.connect(f"file:{api.CACHE_DIR / 'bars.db'}?mode=ro", uri=True, timeout=3)
        bars_rows = _c.execute("SELECT COUNT(*) FROM daily_bar WHERE adjust='qfq' AND code != 'SH.000300'").fetchone()[0]
        _c.close()
    except Exception as _source_error:
        api._record_failure('portfolios.live_funnel', _source_error)
        pass
    #   2) 硬过滤通过（daily_signal n_passed）
    n_passed = None
    _ds = _latest("daily_signal_*.json", "output")
    if _ds:
        try:
            n_passed = api._read_path(_ds).get("n_passed")
        except Exception as _source_error:
            api._record_failure('portfolios.live_funnel', _source_error)
            pass
    #   3) 与买入卡片和待处理面板共用 L2 事件归并（撤销重开、长短线去重）。
    n_pending, pending_errors = None, []
    try:
        from strategy.decision_cards import decision_cards
        aggregated = decision_cards(api.BASE)
        pending_errors = aggregated.get("errors", [])
        if not pending_errors:
            n_pending = sum(card.get("status") == "待审批" for card in aggregated["cards"])
        for error in pending_errors:
            api._record_failure('portfolios.live_funnel.decisions', ValueError(error))
    except Exception as exc:
        pending_errors = [str(exc)]
        api._record_failure('portfolios.live_funnel.decisions', exc)
    #   4) 持仓 + 远期池
    n_held = n_forward = None
    try:
        # ★2026-08-15 修复：固定名 portfolio.json 可能是空残留 → 优先取时间戳最新版
        _pf = _latest("portfolio_*.json", "logs") or _latest("portfolio.json", "logs")
        if _pf:
            _pd = api._read_path(_pf)
            n_held = sum(1 for p in _pd.get("positions", []) if p.get("status") == "holding")
    except Exception as _source_error:
        api._record_failure('portfolios.live_funnel', _source_error)
        pass
    try:
        _pt = _latest("pitch_track_pool_*.json", "logs")
        if _pt:
            n_forward = len(api._read_path(_pt).get("entries", []))
    except Exception as _source_error:
        api._record_failure('portfolios.live_funnel', _source_error)
        pass
    #   5) 因子数（manifest）
    n_factors = None
    try:
        import glob as _gf
        _mf = sorted(_gf.glob(str(api.BASE / "logs" / "factor_manifest*.json")), key=_os.path.getmtime)
        if not _mf:
            _mf = sorted(_gf.glob(r"data\factorpool\output\factor_manifest_*.json"),
                         key=_os.path.getmtime)
        if _mf:
            _md = json.load(open(_mf[-1], encoding="utf-8"))
            _lst = _md.get("factors") if isinstance(_md.get("factors"), list) else _md.get("manifest")
            if _lst is None and isinstance(_md, dict):
                _lst = [k for k in _md if k not in ("date", "n_factors", "health_date", "note")]
            n_factors = len(_lst) if _lst else _md.get("n_factors")
    except Exception as _e:
        api._record_failure('portfolios.live_funnel', _e)
        print(f"[live_funnel] manifest 读取失败: {_e}", flush=True)
        pass
    return {
        "ok": True,
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "opp_date": opp_date,
        "pending_available": not pending_errors, "pending_errors": pending_errors,
        "funnel": [
            {"name": "源头数据", "n": bars_rows, "desc": "bars.db qfq 全市场日线行数"},
            {"name": "因子库", "n": n_factors, "desc": "因子池 manifest 当前记录"},
            {"name": "硬过滤通过", "n": n_passed, "desc": "非ST/退市/市值≥50亿/流动性≥0.1亿（daily_signal）"},
            {"name": "机会池", "n": opp_n, "desc": "全市场信号机会（长线）"},
            {"name": "Pitch 候选", "n": pitch_total, "desc": f"长线 {pitch_n} + 短线 {tech_n}，通过门槛/直通/共识"},
            {"name": "待审批", "n": n_pending, "desc": "L2 决策卡片当前待审批，撤销后重开"},
            {"name": "持仓", "n": n_held, "desc": "真实持仓（≤5 纪律）"},
            {"name": "远期池", "n": n_forward, "desc": "入池后追踪 T+1/5/20/60 实盘验证"},
        ],
        "ratio_pitch": round(pitch_total / opp_n, 3) if opp_n else None,
        "elimination": elim,        # ★#71 淘汰原因（为什么 443 → 10）
        "pitch_types": pitch_types, # ★#71 Pitch 类型分布（长线侧重哪些类型）
    }


def live_turnlow_top(api, top_n: int = 20) -> dict:
    """★2026-08-15 turn_low 防守主力参考：daily_scores 最新 CSV 的 turnover_rank topN（rank 大=低换手）
    定位：L1 参考（主力组合候选，非买入指令）；40日调仓、T+1、无止损无择时（定稿形态）。
    数据边界：turn 2019+ 唯一可验证；当前文件覆盖 88.9%（周一 19:15 链后 100%）。"""
    import glob as _g
    import os as _os
    import sqlite3 as _sq
    fs = sorted(_g.glob(r"data\factorpool\output\daily_scores\daily_*.csv"),
                key=os.path.getmtime)
    if not fs:
        return {"ok": False, "error": "无 daily_scores 文件"}
    try:
        import pandas as pd
        d = pd.read_csv(fs[-1])
        date = str(d.iloc[0, 0]) if len(d) else ""
        tr = [c for c in d.columns if "turnover_rank" in str(c).lower()]
        if not tr:
            return {"ok": False, "error": "无 turnover_rank 列", "file": os.path.basename(fs[-1])}
        col = tr[0]
        cov = float(d[col].notna().mean())
        top = d.nlargest(top_n, col)[["code", col]].dropna(subset=[col])
        # 名字映射
        names = {}
        try:
            con = _sq.connect(f"file:{api.CACHE_DIR / 'stock_basic.db'}?mode=ro", uri=True)
            names = dict(con.execute("SELECT code, name FROM stock_basic").fetchall())
            con.close()
        except Exception as _source_error:
            api._record_failure('portfolios.live_turnlow_top', _source_error)
            pass
        items = [{"code": str(row["code"]), "name": names.get(str(row["code"]), ""),
                  "rank": float(row[col])} for _, row in top.iterrows()]
        return {"ok": True, "date": date, "file": os.path.basename(fs[-1]),
                "coverage_pct": round(cov * 100, 1), "top_n": len(items), "items": items,
                "note": "turn_low 防守主力参考：40日调仓 top20、T+1、无止损无择时（+15.9%/-8.7%/1.11 · 2019+ 唯一可验证）"}
    except Exception as e:
        api._record_failure('portfolios.live_turnlow_top', e)
        return {"ok": False, "error": str(e)[:120]}


def portfolio_perf(api) -> dict:
    """★2026-08-11 百轮#40：组合绩效——持仓逐日等权收益串成净值曲线 + 回撤 + 交易统计
    ★百轮#69 升级：① bars 读取合并增量库（主库 + 最近 3 个 immutable——原只读主库，
    增量写入后曲线缺最新日，load_panel 同类隐患）② 基准对比 SH.000300（沪深300 同期净值 + 超额）。
    数据源：持仓 entry_date→最新 逐日收盘（bars immutable）+ portfolio.history"""
    import sys as _s
    if str(api.BASE) not in _s.path:
        _s.path.insert(0, str(api.BASE))
    try:
        import sqlite3
        from pathlib import Path as _P
        from strategy.portfolio import _load
        pf = _load()
        positions = [p for p in pf.get("positions", [])
                     if p.get("status") in ("holding", "over_limit")]
        if not positions:
            return {"ok": True, "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "n_pos": 0, "series": [], "stats": {}, "note": "无持仓"}
        def _dbs():
            return [str(api.CACHE_DIR / "bars.db")]
        def _ro(p):
            return f"{_P(p).as_uri()}?mode=ro"
        def _fetch(code, ed, adjust="qfq"):
            out = {}
            for db in _dbs():
                try:
                    con = sqlite3.connect(_ro(db), uri=True, timeout=3)
                    rows = con.execute(
                        "SELECT date, close FROM daily_bar WHERE code=? AND date>=? AND adjust=? ORDER BY date",
                        (code, ed, adjust)).fetchall()
                    con.close()
                    for dt, cl in rows:
                        if cl is not None:
                            out[dt] = float(cl)   # 增量库覆盖主库（同 key 后写覆盖）
                except Exception as _source_error:
                    api._record_failure('portfolios.portfolio_perf', _source_error)
                    continue
            return out
        daily = {p.get("code", ""): _fetch(p.get("code", ""), p.get("entry_date") or "2000-01-01")
                 for p in positions}
        # 基准：沪深300（从最早持仓日对齐）
        ed0 = min((p.get("entry_date") or "2000-01-01") for p in positions)
        bench = _fetch("SH.000300", ed0, adjust="none")
        # 等权组合日收益 → 净值
        date_set = sorted(set().union(*[set(d.keys()) for d in daily.values()]))
        nav, dates, cum = 1.0, [], []
        prev = {c: None for c in daily}
        daily_rows = []   # ★#109 逐日明细（组合日收益/基准日收益——T+1 首日起自动填充）
        for dt in date_set:
            rets = []
            for c, m in daily.items():
                if dt in m and prev[c] is not None:
                    rets.append(m[dt] / prev[c] - 1)
            for c, m in daily.items():
                if dt in m:
                    prev[c] = m[dt]
            if rets:
                nav *= (1 + sum(rets) / len(rets))
            dates.append(dt)
            cum.append(nav)
            daily_rows.append({
                "date": dt,
                "comb_ret": round(sum(rets) / len(rets), 4) if rets else None,
            })
        # 基准净值（对齐组合日期序列）
        b_prev = None
        b_nav, bench_cum = 1.0, []
        for dt in dates:
            if dt in bench:
                if b_prev is not None:
                    b_nav *= bench[dt] / b_prev
                b_prev = bench[dt]
            bench_cum.append(b_nav)
        # 回撤
        peak, dd = 1.0, []
        for v in cum:
            peak = max(peak, v)
            dd.append(v / peak - 1)
        max_dd = min(dd) if dd else 0.0
        total_ret = cum[-1] - 1 if cum else 0.0
        bench_ret = bench_cum[-1] - 1 if bench_cum else None
        excess = (total_ret - bench_ret) if bench_ret is not None else None
        # 交易统计
        hist = pf.get("history", [])
        wins = [h for h in hist if h.get("entry_price") and h.get("exit_price")
                and h["exit_price"] > h["entry_price"]]
        trades = [h for h in hist if h.get("entry_price") and h.get("exit_price")]
        avg_trade = (sum(h["exit_price"] / h["entry_price"] - 1 for h in trades) / len(trades)
                     if trades else None)
        return {
            "ok": True,
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "n_pos": len(positions),
            "dates": dates[-120:],        # 最近 120 个交易日（曲线显示）
            "nav": [round(v, 4) for v in cum[-120:]],
            "drawdown": [round(v, 4) for v in dd[-120:]],
            "bench_nav": [round(v, 4) for v in bench_cum[-120:]],   # ★#69 沪深300 同期
            "daily_rows": daily_rows[-20:],   # ★#109 逐日明细（最近 20 日：date/组合日收益）
            "stats": {
                "total_ret": round(total_ret, 4),
                "max_dd": round(max_dd, 4),
                "days": len(dates),
                "n_trades": len(trades),
                "winrate": round(len(wins) / len(trades), 3) if trades else None,
                "avg_trade": round(avg_trade, 4) if avg_trade is not None else None,
                "bench_ret": round(bench_ret, 4) if bench_ret is not None else None,
                "excess": round(excess, 4) if excess is not None else None,   # ★#69 超额
            },
        }
    except Exception as e:
        api._record_failure('portfolios.portfolio_perf', e)
        return {"ok": False, "error": str(e)[:120]}


def live_actions(api) -> dict:
    """★2026-08-11 百轮#51：待处理面板动态化——止损触发 / 待审批 Pitch / 新突破（与 dashboard_actions 同构）"""
    import glob as _g
    import os as _os
    from pathlib import Path as _P
    def _latest(pat, sub):
        fs = sorted([_P(p) for p in _g.glob(str(api.BASE / sub / pat))], key=lambda x: x.stat().st_mtime)
        return fs[-1] if fs else None

    # ① 止损预警（stop_alerts：TRIGGERED 高优先 / NEAR 关注）
    stop_list, n_stop, unavailable = [], 0, []
    _sa = _latest("stop_alerts_*.json", "logs")
    if _sa:
        try:
            sa = api._read_path(_sa)
            es = sa.get("entries", [])
            for e in es:
                st = e.get("status")
                if st == "UNAVAILABLE" or e.get("assessment_complete") is False:
                    unavailable.append({"code": e.get("code"), "name": e.get("name"),
                                        "status": "UNAVAILABLE", "msg": "止损检查证据不足，需核验"})
                if st not in ("TRIGGERED", "NEAR"):
                    continue
                al = e.get("alerts") or []
                msg = "、".join(f"{a.get('rule')}({a.get('detail','')})" for a in al[:2]) or st
                stop_list.append({"code": e.get("code"), "name": e.get("name"),
                                  "status": st, "level": "high" if st == "TRIGGERED" else "mid",
                                  "msg": msg})
            n_stop = len(stop_list)
        except Exception as _source_error:
            api._record_failure('portfolios.live_actions', _source_error)
            pass
    # L2 is the only candidate/approval aggregator; latest undo reopens a card.
    pending = []
    pending_errors = []
    try:
        from strategy.decision_cards import decision_cards
        aggregated = decision_cards(api.BASE)
        pending_errors = aggregated.get("errors", [])
        for error in pending_errors:
            api._record_failure('portfolios.live_actions.decisions', ValueError(error))
        if not pending_errors:
            pending = [{"code": p.get("code"), "name": p.get("name"), "score": p.get("score"),
                        "line": p.get("pitch_line") or ("tech" if p.get("src") == "tech_short" else "long"),
                        "tier": p.get("tier", "")} for p in aggregated["cards"] if p.get("status") == "待审批"]
    except Exception as exc:
        api._record_failure('portfolios.live_actions.decisions', exc)
        pending_errors = [str(exc)]
    # ③ 新突破（tech_pitch NEW）
    new_tech = []
    _tp = _latest("tech_pitch_*.json", "logs")
    if _tp:
        try:
            for e in api._read_path(_tp).get("entries", []):
                if e.get("is_new"):
                    new_tech.append({"code": e.get("code"), "name": e.get("name"), "score": e.get("score")})
        except Exception as _source_error:
            api._record_failure('portfolios.live_actions', _source_error)
            pass
    return {"ok": True, "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "n_stop": n_stop, "n_unavailable": len(unavailable), "unavailable": unavailable, "n_pending": len(pending), "n_new": len(new_tech),
            "pending_available": not pending_errors, "pending_errors": pending_errors,
            "stop": stop_list, "pending": pending, "new_tech": new_tech}
