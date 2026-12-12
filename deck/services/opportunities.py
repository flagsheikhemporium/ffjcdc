# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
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

def live_opp(api) -> dict:
    """机会池全量（★F5：Python 端预打双轨标记 track=科技/价值，JS 端纯渲染）"""
    d = api._read("opp_pool_*.json")
    if not d:
        return {"ok": False, "error": "opp_pool 未生成"}
    ops = d.get("opportunities", [])
    # ★2026-08-12 百轮#74 修复：in_pitch 标记（第 45 轮功能——scan 从未写该字段，
    #   机会池"✅ 审批"绿标一直失效）→ live_opp 响应时按 pitch 列表补标
    # ★2026-08-12 百轮#75：改用 pitch_v2（过滤后）——与 Pitch 展示一致（opp_pool 原始未过滤 11 vs 展示 10）
    try:
        _pv = api._read("pitch_v2_*.json")
        _pcodes = {p.get("code") for p in _pv.get("pitch", [])} if _pv else \
                  {p.get("code") for p in d.get("pitch", [])}
        for o in ops:
            o["in_pitch"] = o.get("code") in _pcodes
    except Exception as _source_error:
        api._record_failure('opportunities.live_opp', _source_error)
        pass
    # ★2026-08-12 百轮#103：降权类型标记（实盘裁决体系落池——浏览机会池即知哪些类型降权）
    #   按 otype_name 匹配 down_warn label（短线情绪/价值重估 → 🔻 降权提示中）
    try:
        _dwl = {x["label"] for x in ((api.live_validation().get("diagnosis") or {}).get("down_warn") or [])}
        for o in ops:
            _otn = o.get("otype_name") or ""
            o["down_type"] = _otn if _otn in _dwl else None
    except Exception as _source_error:
        api._record_failure('opportunities.live_opp', _source_error)
        pass
    cards = {}
    try:
        cf = api._latest_file("策略标注卡片*.json", "output")
        if cf:
            cd = api._read_path(cf)
            if isinstance(cd, dict):
                cd = cd.get("cards", [])
            for c in cd:
                if isinstance(c, dict) and c.get("id"):
                    cards[c["id"]] = c
    except Exception as _source_error:
        api._record_failure('opportunities.live_opp', _source_error)
        pass
    # 双轨标记（复用 stock_check._is_tech：行业白名单 + 创业板/科创板）
    try:
        import sys as _s
        if str(api.BASE) not in _s.path:
            _s.path.insert(0, str(api.BASE))
        from factors.opportunities.stock_check import _is_tech
        for o in ops:
            o["track"] = "科技" if _is_tech(o.get("code", ""), o.get("industry", "")) else "价值"
    except Exception as _source_error:
        api._record_failure('opportunities.live_opp', _source_error)
        for o in ops:
            o["track"] = "价值"
    # 摘要
    # ★2026-08-14 #423 修复：stats 口径与 opportunities 一致——原 d.get("stats") 是"扫描候选"564 只
    #   （阈值筛选前），而 opportunities 是"筛选后入池"449 只 → 前端类型统计条数字与标题 449 对不上
    #   （用户"机会分类改没了"的观感根因）。改用 opportunities 实算 otype 分布。
    from collections import Counter as _Counter
    # ★2026-08-14 stats 排除 suggest 补位（系统建议非机会类型，不混入类型分布统计）
    stats = dict(_Counter(o.get("otype") for o in ops
                          if o.get("otype") and o.get("otype") != "suggest"))
    n_tech = sum(1 for o in ops if o.get("track") == "科技")
    n_value = sum(1 for o in ops if o.get("track") == "价值")
    # ★F5：总览摘要数据（gate 闸门/审计/择时——JS 端重建 overview 用）
    overview = {}
    try:
        ds = api._read("daily_signal_*.json", "output")   # ★2026-08-10 时间戳版 glob（固定名被锁）
        af = api._latest_file("data_audit_report_*.json", "report")
        da = api._read_path(af) if af else {}
        overview = {
            "gate_ok": ds.get("gate", {}).get("ok") is True,
            "gate_reason": ds.get("gate", {}).get("reason", ""),
            "audit_blocked": da.get("blocked") is not False,
            "audit_block_reason": da.get("block_reason", ""),
            "audit_health": da.get("health", 0),
            "audit_pass": da.get("n_pass", 0),
            "audit_fail": da.get("n_fail", 0),
            "regime_cn": {"strong_uptrend": "强势上行", "uptrend": "上行", "choppy": "震荡",
                          "downtrend": "下行", "strong_downtrend": "深度下行"}.get(
                              ds.get("regime_label", ""), ds.get("regime_label", "—")),
            "regime_level": {"full": "满仓", "half": "减仓", "exit": "离场"}.get(
                ds.get("regime_level", ""), "—"),
            "regime_cash": ds.get("regime_cash_ratio", 0),
            "n_passed": ds.get("n_passed", "—"),
            "advice": str(ds.get("advice", "—"))[:60],
        }
    except Exception as _source_error:
        api._record_failure('opportunities.live_opp', _source_error)
        pass
    # ★2026-08-11 百轮#46：Pitch 一致性——机会池页展示的 pitch 用 pitch_v2（已过持有期过滤），
    #   与 Pitch 决策台同源（opp_pool.pitch 11 只未过滤 vs pitch_v2 10 只会让两页数字不一致）
    pitch_show = d.get("pitch", [])
    try:
        _pv = api._read("pitch_v2_*.json")
        if _pv and _pv.get("pitch"):
            pitch_show = _pv.get("pitch")
    except Exception as _source_error:
        api._record_failure('opportunities.live_opp', _source_error)
        pass
    # ★2026-08-12 用户需求#180：系统建议标记 + 补位——daily_signal 的 hold_plan（策略决策池 20 只）
    #   与 scan 触发信号（196 只）是两条管线，建议里不在机会池的补进来（📌 建议标记），
    #   用户机会池一屏看全系统建议
    n_suggested = 0
    try:
        _sdg = api._read("daily_signal_*.json", "output")
        _holds = _sdg.get("hold_plan") or []
        if _holds:
            _hmap = {x.get("code"): x for x in _holds}
            _have = {o.get("code") for o in ops}
            for o in ops:
                if o.get("code") in _hmap:
                    o["suggested"] = True
                    n_suggested += 1
            for _c, _h in _hmap.items():
                if _c not in _have:
                    # ★2026-08-14 补位条目标记修复：otype 用 "suggest"（非有效机会类型），
                    #   避免 stats 类型分布统计出"今日信号"8 条污染（用户"机会分类"观感）；
                    #   前端按 suggested=True 显示"系统建议"标记，不混入正常机会统计
                    ops.append({"code": _c, "name": _h.get("name") or _c, "otype": "suggest",
                                "score": None, "suggested": True, "track": "价值",
                                "note": "系统建议（策略决策池）", "industry": ""})
                    _have.add(_c)
                    n_suggested += 1
    except Exception as _source_error:
        api._record_failure('opportunities.live_opp', _source_error)
        pass
    return {
        "ok": True,
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "date": d.get("date", ""),
        "n": d.get("n", len(ops)),
        "n_suggested": n_suggested,
        "thresholds": d.get("thresholds", {}),
        "stats": stats,
        "n_tech": n_tech, "n_value": n_value,
        "opportunities": ops,
        "pitch": pitch_show,
        "cards": cards,
        "overview": overview,
        "file": api._latest_file("opp_pool_*.json").name if api._latest_file("opp_pool_*.json") else "",
    }


def live_tech(api) -> dict:
    """科技突破池全量（logs/tech_pitch_*.json 最新）"""
    d = api._read("tech_pitch_*.json")
    if not d:
        return {"ok": False, "error": "tech_pitch 未生成"}
    return {
        "ok": True,
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "threshold": d.get("threshold", 62),
        "pool_date": d.get("pool_date", ""),
        "entries": d.get("entries", []),
        "new_codes": d.get("new_codes", []),
        "file": api._latest_file("tech_pitch_*.json").name if api._latest_file("tech_pitch_*.json") else "",
    }
