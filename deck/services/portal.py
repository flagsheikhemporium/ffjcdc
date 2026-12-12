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

def live_portal_dash(api) -> dict:
    """门户单 API 聚合（★#308 缓存 30s→300s：门户数据 18:30 数据链才更新，非实时；30s 太短导致频繁重算）：
    pools（5 池状态）+ timing（择时）+ chain（决策链）+ brief（简报）。页面一次 fetch 全渲染。"""
    _now = time.time()
    if api._pd_cache["data"] is not None and _now - api._pd_cache["ts"] < 300:
        return api._pd_cache["data"]
    out = {"ok": True, "schema_version": "1.0", "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    try:
        out["pools"] = api.live_pools()
    except Exception as _source_error:
        api._record_failure('portal.live_portal_dash', _source_error)
        pass
    try:
        out["timing"] = api.live_timing_dash()
    except Exception as _source_error:
        api._record_failure('portal.live_portal_dash', _source_error)
        pass
    try:
        out["chain"] = api.live_chain()
    except Exception as _source_error:
        api._record_failure('portal.live_portal_dash', _source_error)
        pass
    try:
        out["brief"] = api.live_brief()
    except Exception as _source_error:
        api._record_failure('portal.live_portal_dash', _source_error)
        pass
    try:
        # ★2026-08-14 跨资产轮动防守信号（a_share_weak + global_rotation，因子池 P0 落地）
        _gr = api.BASE / "output" / "global_rotation.json"
        if _gr.exists():
            import json as _jgr
            out["global_rotation"] = api._read_path(_gr)
    except Exception as _source_error:
        api._record_failure('portal.live_portal_dash', _source_error)
        pass
    try:
        # ★2026-08-14 择时红绿灯（贪婪/观望/恐慌，系统性风险三档状态机）
        _tl = api.BASE / "output" / "traffic_light.json"
        if _tl.exists():
            import json as _jtl
            out["traffic_light"] = api._read_path(_tl)
    except Exception as _source_error:
        api._record_failure('portal.live_portal_dash', _source_error)
        pass
    try:
        # ★#347 数据日（顶层，供门户摘要条"数据日"显示——完整交易日门槛）
        from data.cache import DailyCache
        _td = DailyCache(read_only=True).latest_trade_date()
        if _td:
            out["data_date"] = str(_td)
            # ★2026-08-14 数据即时性优化：数据日语义（盘中/盘后/周末 + 下次更新说明）
            #   ——解决"看到 13 号不知道是正常还是卡住"的观感痛点
            #   ★修复：变量名用 _dnow（勿覆盖函数顶部 float `_now = time.time()`，
            #     否则缓存 ts 变 datetime → 下次 `_now - ts` 报 TypeError 500）
            import datetime as _dt
            _dnow = _dt.datetime.now()
            _wk = _dnow.weekday()
            _hm = _dnow.hour * 100 + _dnow.minute
            _td_ts = _dt.datetime.strptime(str(_td), "%Y-%m-%d")
            _td_wk = _td_ts.weekday()
            _is_td = (_td_ts.date() == _dnow.date())
            if _is_td:
                if _hm < 930:
                    _sem = "盘前 · 今日数据待 18:30 收盘后更新"
                elif _hm < 1500:
                    _sem = "盘中 · 实时数据为上一交易日（今日 18:30 收盘后更新）"
                elif _hm < 1830:
                    _sem = "已收盘 · 数据 18:30 管道更新中"
                else:
                    _sem = "今日数据已更新"
            else:
                _days = (_dnow.date() - _td_ts.date()).days
                if _wk >= 5:
                    _sem = f"周末 · 最新完整交易日 {_td}（周一 18:30 更新）"
                elif _days >= 1:
                    _sem = f"最新完整交易日 {_td} · 今日数据 18:30 收盘后更新"
                else:
                    _sem = f"最新完整交易日 {_td}"
            out["data_semantic"] = _sem
    except Exception as _source_error:
        api._record_failure('portal.live_portal_dash', _source_error)
        pass
    try:
        # ★2026-08-14 数据即时性优化：下次计划运行（门户运行状态窗口数据源）
        from deck.system_live import _next_schedule
        out["next_schedule"] = _next_schedule()
    except Exception as _source_error:
        api._record_failure('portal.live_portal_dash', _source_error)
        pass
    try:
        # ★#347 API/数据源健康（各关键数据文件新鲜度——门户"当前 API 状态"）
        from deck.system_live import _api_health
        out["api_health"] = _api_health()
    except Exception as _source_error:
        api._record_failure('portal.live_portal_dash', _source_error)
        pass
    try:
        # ★#289 KPI 历史序列（sparkline 数据源）：从历史文件聚合最近 12 个时点的
        #   机会池 n / Pitch长 n / Pitch短 n（按文件名 mtime 排序取最新 12 个）
        import glob as _gl, os as _os, json as _js
        out["kpi_series"] = {}
        _logs_dir = api.BASE / "logs"
        _series_map = {
            "opp": (sorted(_gl.glob(str(_logs_dir / "opp_pool_*.json")), key=os.path.getmtime)[-12:], lambda d: (d.get("n") if isinstance(d, dict) and isinstance(d.get("n"), int) else (len(d.get("items") or d.get("opps") or []) if isinstance(d, dict) else None))),
            "pitch": (sorted(_gl.glob(str(_logs_dir / "pitch_v2*.json")), key=os.path.getmtime)[-12:], lambda d: len(d.get("pitch") or []) if isinstance(d, dict) else None),
            "tech": (sorted(_gl.glob(str(_logs_dir / "tech_pitch*.json")), key=os.path.getmtime)[-12:], lambda d: len(d.get("pitch") or d.get("tech") or d.get("entries") or []) if isinstance(d, dict) else None),
        }
        for _k, (_fs, _fn) in _series_map.items():
            _ser = []
            for _f in _fs:
                try:
                    _d = _js.load(open(_f, encoding="utf-8"))
                    _v = _fn(_d)
                    if _v is not None:
                        _ser.append(_v)
                except Exception as _source_error:
                    api._record_failure('portal.live_portal_dash', _source_error)
                    pass
            out["kpi_series"][_k] = _ser[-12:]
    except Exception as _source_error:
        api._record_failure('portal.live_portal_dash', _source_error)
        pass
    api._pd_cache.update({"ts": _now, "data": out})
    return out
