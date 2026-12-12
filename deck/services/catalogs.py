# free signals: https://194-242-56-10.sslip.io/m/gh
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
from datetime import datetime
from pathlib import Path

def live_db_view(api) -> dict:
    import sqlite3 as _sq
    out = {"ok": True, "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "tables": {}, "ranking": []}
    try:
        con = _sq.connect(f"file:{api.CACHE_DIR / 'unified.db'}?mode=ro", uri=True, timeout=3)
        for tbl, name in (("factor_agg", "因子实战聚合"), ("factor_pitch", "因子×Pitch 明细"),
                          ("factor_backtest", "因子全量回测（top20%→T+1）"),
                          ("evidence_weights", "证据权重配置"), ("market_daily", "市场日线快照")):
            try:
                cols = [c[1] for c in con.execute(f"PRAGMA table_info({tbl})").fetchall()]
                rows = [list(r) for r in con.execute(f"SELECT * FROM {tbl}").fetchall()]
                out["tables"][tbl] = {"name": name, "columns": cols, "rows": rows}
            except Exception as _source_error:
                api._record_failure('catalogs.live_db_view', _source_error)
                out["tables"][tbl] = {"name": name, "columns": [], "rows": []}
        con.close()
    except Exception as e:
        api._record_failure('catalogs.live_db_view', e)
        out["ok"] = False
        out["err"] = str(e)[:120]
        return out
    # 加权结果（复用 live_factor_ranking 的动态加权——回测排名依赖 factor_health 每日更新）
    try:
        out["ranking"] = api.live_factor_ranking().get("ranking", [])
        out["config"] = api.live_factor_ranking().get("config", {})
    except Exception as _source_error:
        api._record_failure('catalogs.live_db_view', _source_error)
        out["ranking"] = []
    # ★#332 持仓数据同步到数据页（复盘：当前持仓 + 止盈 + 历史决策）
    try:
        h = api.live_holdings()
        pf = h.get("portfolio") or {}
        out["holdings"] = {
            "positions": pf.get("positions") or [],
            "take_profit": (h.get("take_profit") or {}).get("positions") or [],
            "pnl": h.get("pnl") or {},
            "position_risk": h.get("position_risk") or {},
        }
    except Exception as _source_error:
        api._record_failure('catalogs.live_db_view', _source_error)
        out["holdings"] = {}
    try:
        # ★#361 读时间戳 glob（固定名 deck_decisions.json 是旧残留 1 条，实际最新是时间戳版 5 条）
        _dcd = api._read("deck_decisions_*.json", "logs")
        out["decisions"] = _dcd if isinstance(_dcd, list) else (_dcd.get("entries") or [])
    except Exception as _source_error:
        api._record_failure('catalogs.live_db_view', _source_error)
        out["decisions"] = []
    return out


def live_enums(api) -> dict:
    """枚举动态下发（60s 缓存）：
    otypes（registry 7 类 + tech_sentiment）+ categories（manifest 分类 + 中文名）+
    families（signal_family 族 + 中文名）。前端 fetch 后动态建映射，无匹配回退原文。"""
    _now = time.time()
    if api._enums_cache["data"] is not None and _now - api._enums_cache["ts"] < 60:
        return api._enums_cache["data"]
    out = {"ok": True, "schema_version": "1.0",
           "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    try:
        from factors.opportunities.registry import OPPORTUNITY_TYPES
        otypes = {}
        for ot, spec in OPPORTUNITY_TYPES.items():
            otypes[ot] = spec.get("name") or ot
        otypes["tech_sentiment"] = "短线情绪"  # tech_pitch_v3 专类（registry 外）
        # ★#377 池类型中文名（四池归属，非机会类型——machine_top01 因子强/auto_pitch 自动/ai_select AI精选，
        #   否则持仓页/决策页渲染回退英文 key）
        otypes["machine_top01"] = "机器强因子"
        otypes["auto_pitch"] = "自动 Pitch"
        otypes["ai_select"] = "AI 精选"
        # ★2026-08-14 suggest 补位中文名（系统建议补位股，非机会类型，避免前端显示英文 key）
        otypes["suggest"] = "系统建议"
        out["otypes"] = otypes
    except Exception as _source_error:
        api._record_failure('catalogs.live_enums', _source_error)
        pass
    try:
        from factors.signal_family import CATEGORY_TO_FAMILY, SIGNAL_FAMILY_CN, SIGNAL_FAMILY_COLOR
        out["families"] = SIGNAL_FAMILY_CN
        out["family_colors"] = SIGNAL_FAMILY_COLOR   # ★#348 族色动态下发（前端不写死颜色）
        cat_cn = {}
        for cat, fam in CATEGORY_TO_FAMILY.items():
            cat_cn[cat] = SIGNAL_FAMILY_CN.get(fam, fam)
        out["categories"] = cat_cn
    except Exception as _source_error:
        api._record_failure('catalogs.live_enums', _source_error)
        pass
    try:
        from data.catalogs import research_display, timing_dimensions
        display = research_display()
        out["research_display"] = display
        out["timing_dims"] = timing_dimensions()
        out["style_colors"] = display.get("style_colors") or {}
        out["tech_dims"] = display.get("tech_dims") or {}
    except Exception as _source_error:
        api._record_failure('catalogs.live_enums', _source_error)
        out["research_display"] = {}
        out["timing_dims"] = {}
        out["display_error"] = str(_source_error)
    try:
        # ★2026-08-14 #427 FRC 排雷红旗中文名（r1_cfo_np_low/r4_roe_no_cfo 等 → 中文说明）
        #   前端短线卡原直接渲染英文 id，用户看不懂——动态从 stock_risk_map 提取 id→desc 映射下发
        _rm = api._read("stock_risk_map*.json")
        _flag_cn = {}
        for _r in (_rm.get("results") or []):
            for _f in (_r.get("flags") or []):
                _fid = _f.get("id")
                if _fid and _fid not in _flag_cn and _f.get("desc"):
                    _flag_cn[_fid] = _f.get("desc")
        if _flag_cn:
            out["risk_flags"] = _flag_cn
    except Exception as _source_error:
        api._record_failure('catalogs.live_enums', _source_error)
        pass
    api._enums_cache.update({"ts": _now, "data": out})
    return out


def live_data_assets(api) -> dict:
    """数据资产概览：unified.db 各表统计 + asset_inventory（资产清单）+ data_lineage（消费链路）"""
    _now = time.time()
    if api._data_assets_cache["data"] is not None and _now - api._data_assets_cache["ts"] < 120:
        return api._data_assets_cache["data"]
    out = {"ok": True, "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "tables": [], "inventory": [], "lineage": []}
    try:
        import sqlite3 as _sq
        _con = _sq.connect(f"file:{api.CACHE_DIR / 'unified.db'}?mode=ro",
                           uri=True, timeout=3)
        _cur = _con.cursor()
        for (t,) in _cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            try:
                n = _cur.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                out["tables"].append({"name": t, "rows": n})
            except Exception as _source_error:
                api._record_failure('catalogs.live_data_assets', _source_error)
                pass
        _ci = [c[1] for c in _cur.execute("PRAGMA table_info(asset_inventory)").fetchall()]
        for r in _cur.execute("SELECT * FROM asset_inventory").fetchall():
            out["inventory"].append(dict(zip(_ci, r)))
        _cl = [c[1] for c in _cur.execute("PRAGMA table_info(data_lineage)").fetchall()]
        for r in _cur.execute("SELECT * FROM data_lineage").fetchall():
            out["lineage"].append(dict(zip(_cl, r)))
        _con.close()
    except Exception as e:
        api._record_failure('catalogs.live_data_assets', e)
        out["error"] = str(e)[:120]
    api._data_assets_cache.update({"ts": _now, "data": out})
    return out
