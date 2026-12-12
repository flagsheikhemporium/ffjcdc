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

def live_calendar(api) -> dict:
    """★2026-08-11 百轮#53：数据就绪日历——远期池各 horizon（T+1/T+5/T+20/T+60）当前样本数 + 就绪进度
    用户等待数据时的确定性：今天哪些入池股到了哪个 horizon？下一个就绪日是哪天、届时新增多少？
    ★2026-08-12 #150 性能：数据源 mtime 版本缓存（原每次 5.7s 全量重算 → 命中 5ms）"""
    import glob as _g
    import os as _os
    _now = time.time()
    _ver = api._bars_version()
    if api._cal_cache["data"] is not None and api._cal_cache.get("ver") == _ver \
            and _now - api._cal_cache["ts"] < 300:
        return api._cal_cache["data"]
    import sqlite3
    from pathlib import Path as _P
    try:
        from pathlib import Path as _P2
        _dayset = set()
        _db_paths = [str(api.CACHE_DIR / "bars.db")]
        for _p in _db_paths:
            try:
                con = sqlite3.connect(_P2(_p).as_uri() + "?mode=ro",
                                      uri=True, timeout=3)
                _dayset.update(r[0] for r in con.execute(
                    "SELECT DISTINCT date FROM daily_bar").fetchall())
                con.close()
            except Exception as _source_error:
                api._record_failure('market.live_calendar', _source_error)
                continue
        days = sorted(_dayset)
    except Exception as _source_error:
        api._record_failure('market.live_calendar', _source_error)
        days = []
    # 远期池
    fs = sorted([_P(p) for p in _g.glob(str(api.BASE / "logs" / "pitch_track_pool_*.json"))],
                key=lambda x: x.stat().st_mtime)
    entries = []
    if fs:
        try:
            entries = api._read_path(Path(fs[-1])).get("entries", [])
        except Exception as _source_error:
            api._record_failure('market.live_calendar', _source_error)
            entries = []
    horizons = {"t1": 1, "t5": 5, "t20": 20, "t60": 60}

    def _fwd_days(from_date, n):
        """从 from_date 起第 n 个未来交易日（工作日预估：跳周末；bars 未覆盖的未来用日历推）"""
        import datetime as _dt
        try:
            d = _dt.date.fromisoformat(from_date)
        except Exception as _source_error:
            api._record_failure('market.live_calendar', _source_error)
            return None
        cnt = 0
        while cnt < n:
            d += _dt.timedelta(days=1)
            if d.weekday() < 5:
                cnt += 1
        return d.isoformat()

    out = {}
    for h, n in horizons.items():
        have = 0
        rets = []
        due_dates = set()
        for e in entries:
            ed = e.get("entry_date")
            fw = e.get("fwd", {}) or {}
            if fw.get(h) and fw[h].get("ret") is not None:
                have += 1
                rets.append(fw[h]["ret"])   # ★#87 收集已就绪样本收益
                continue
            if ed and ed in days:
                i = days.index(ed)
                j = i + n
                if j < len(days):
                    due_dates.add(days[j])
                else:
                    est = _fwd_days(days[-1], n - (len(days) - 1 - i))
                    if est:
                        due_dates.add(est)   # ★未来日期预估（bars 未覆盖）
        # 下一个就绪日（最早的未来到期日）
        next_due = None
        if due_dates:
            today = days[-1]
            future = sorted(d for d in due_dates if d > today)
            next_due = future[0] if future else sorted(due_dates)[0]
        out[h] = {
            "label": f"T+{n}",
            "have": have,
            "total": len([e for e in entries if e.get("entry_date") in days]),
            "pending": len(due_dates),
            "next_due": next_due,
            # ★#87 已就绪样本平均收益（红涨绿跌口径，UI 用：正=红/负=绿）
            "avg_ret": round(sum(rets) / len(rets), 4) if rets else None,
            "win": round(sum(1 for r in rets if r > 0) / len(rets), 3) if rets else None,
            "n_done": len(rets),
        }
    _out = {"ok": True, "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "last_trade_day": days[-1] if days else None,
            "n_entries": len(entries), "horizons": out}
    api._cal_cache.update({"ts": _now, "data": _out, "ver": _ver})
    return _out


def live_rotation_calendar(api) -> dict:
    """★2026-08-13 #329 A股择时轮动日历：F3 月度风格状态机（dominant 历史）+
    factor_style_rotation（当前风格 + boost/trim 因子族）+ 日历效应窗口（H16/H17/CAL）。
    一次 fetch 全渲染：当前风格徽章 + 近 24 月风格轮动时间轴 + 未来日历节点。"""
    import csv as _csv
    from collections import Counter as _Counter
    out = {"ok": True, "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "current_style": None, "style_history": [], "style_dist": {},
           "weights": {}, "cal_win": None, "cal_month": {}, "cal_upcoming": []}
    # 1) F3 月度风格历史（dominant 序列）
    try:
        if api._STYLE_STATE_CSV.exists():
            rows = list(_csv.DictReader(api._STYLE_STATE_CSV.read_text(encoding="utf-8-sig").splitlines()))
            if rows:
                out["style_dist"] = {k: v for k, v in _Counter(r.get("dominant") for r in rows if r.get("dominant")).items()}
                out["style_history"] = [{"date": r.get("date", "")[:7], "dominant": r.get("dominant")}
                                        for r in rows[-24:]]
                out["current_style"] = rows[-1].get("dominant")
    except Exception as _source_error:
        api._record_failure('market.live_rotation_calendar', _source_error)
        pass
    # 2) factor_style_rotation（当前风格 + boost/trim 权重）
    try:
        fs = sorted(api._UI_DATA_DIR.glob("factor_style_rotation_*.json"), key=lambda p: p.stat().st_mtime)
        if fs:
            sr = api._clean_nan(api._read_path(fs[-1]))
            if sr.get("current_style"):
                out["current_style"] = sr["current_style"]
            out["weights"] = sr.get("weights", {})
    except Exception as _source_error:
        api._record_failure('market.live_rotation_calendar', _source_error)
        pass
    # 3) 日历效应窗口（复用 timing_dash）
    try:
        td = api.live_timing_dash()
        out["cal_win"] = td.get("cal_win")
        out["cal_month"] = td.get("cal_month") or {}
        out["cal_upcoming"] = td.get("cal_upcoming") or []
    except Exception as _source_error:
        api._record_failure('market.live_rotation_calendar', _source_error)
        pass
    return out


def live_auction(api) -> dict:
    """★2026-08-14 #424 竞价因子展示（用户"竞价因子界面没有"）
    当日竞价强度排名 + 过热回避标记（strength≥6 高开放量 → 机会池减分防追高）
    + 机会池内过热股（auction_heat）。5min 缓存。"""
    import time as _t
    _c = getattr(api.live_auction, "_cache", None)
    if _c and _t.time() - _c[0] < 300:
        return _c[1]
    try:
        if str(api.BASE) not in sys.path:
            sys.path.insert(0, str(api.BASE))
        from factors.opportunities.scan import load_auction_signals
        sig = load_auction_signals()
        if not sig:
            return {"ok": False, "error": "无竞价信号数据（供应商 1 分钟未交付，待新浪降级补拉）"}
        d8 = sorted(sig.keys())[-1]
        day = sig[d8]
        import sqlite3 as _sq
        con = _sq.connect(f"file:{api.CACHE_DIR / 'stock_basic.db'}?mode=ro", uri=True)
        meta = {r[0]: (r[1], r[2] or "") for r in con.execute(
            "SELECT code, name, industry FROM stock_basic").fetchall()}
        con.close()
        rows = []
        for c, s in day.items():
            if not isinstance(s, dict):
                continue
            rows.append({
                "code": c,
                "name": (meta.get(c) or ("", ""))[0],
                "industry": (meta.get(c) or ("", ""))[1],
                "gap": round(float(s.get("gap") or 0), 4),
                "v30_ratio": round(float(s.get("v30_ratio") or 0), 3),
                "first5_ratio": round(float(s.get("first5_ratio") or 0), 3),
                "strength": round(float(s.get("strength") or 0), 1),
            })
        rows.sort(key=lambda x: -x["strength"])
        try:
            _d = api._read("opp_pool_*.json")
            in_pool = {o["code"] for o in _d.get("opportunities", [])} if _d else set()
        except Exception as _source_error:
            api._record_failure('market.live_auction', _source_error)
            in_pool = set()
        for r in rows:
            r["in_pool"] = r["code"] in in_pool
            r["hot"] = r["strength"] >= 6
        hot = [r for r in rows if r["hot"]]
        out = {
            "ok": True,
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "date": d8,
            "n": len(rows),
            "n_hot": len(hot),
            "hot_in_pool": [r for r in hot if r["in_pool"]],
            "top": rows[:30],
            "hot": hot[:30],
        }
        api.live_auction._cache = (_t.time(), out)
        return out
    except Exception as e:
        api._record_failure('market.live_auction', e)
        return {"ok": False, "error": str(e)[:120]}


def live_timing_dash(api) -> dict:
    """择时面板单 API 聚合（60s 缓存 + 数据源版本失效）：
    score/dims/regime_fit/style_state + spark 序列（regime 近12月 pos）+
    cal_win 当前窗口 + cal_upcoming 未来预告 + cal_month CAL 月收益 +
    温度/拥挤度 + fresh 新鲜度。页面一次 fetch 全渲染。"""
    _now = time.time()
    _ver = api._bars_version()
    if api._td_cache["data"] is not None and api._td_cache["ver"] == _ver \
            and _now - api._td_cache["ts"] < 60:
        return api._td_cache["data"]
    out = {"ok": True, "schema_version": "1.0", "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    try:
        # 1) 主数据：最新 timing_system_*.json（mtime 取最新）
        _fs = sorted(glob.glob(str(api.BASE / "output" / "timing_system_*.json")),
                     key=os.path.getmtime)
        if _fs:
            out["timing"] = api._read_path(Path(_fs[-1]))
        # 2) sparkline 序列（★#155 深度打磨：真实历史，按时间序取全部历史文件）
        #    ① score_hist：★#172 优先读 timing_history 跨日序列（择时历史归档器），
        #       fallback timing_system_*.json 当日多次评估走势
        #    ② temp_hist：外包情绪温度计 temp（低=恐慌买入区）
        #    ③ width_hist：快照 width5（行业宽度 5 日动量占比）
        #    ④ crowd_hist：crowding pctile_252（冷清=机会区）
        #    ⑤ temp_components：温度计五指标构成（迷你条）
        try:
            _ths = []
            _thf = sorted(glob.glob(str(api.BASE / "logs" / "timing_history_*.json")),
                          key=os.path.getmtime)
            if _thf:
                try:
                    _thd = api._read_path(Path(_thf[-1]), historical=True)
                    _ths = _thd.get("score_series") or []
                except Exception as _source_error:
                    api._record_failure('market.live_timing_dash', _source_error)
                    _ths = []
            if not _ths:
                for _f in sorted(glob.glob(str(api.BASE / "output" / "timing_system_*.json")),
                                 key=os.path.getmtime):
                    try:
                        _tj = api._read_path(Path(_f), historical=True)
                        _ths.append(round(_tj.get("score", 0), 1))
                    except Exception as _source_error:
                        api._record_failure('market.live_timing_dash', _source_error)
                        continue
            if _ths:
                out["score_hist"] = _ths
        except Exception as _source_error:
            api._record_failure('market.live_timing_dash', _source_error)
            pass
        try:
            _sd = "data/factorpool/output"
            _ths2 = []
            for _f in sorted(glob.glob(_sd + "/market_emotion_temp*.json"),
                             key=os.path.getmtime):
                try:
                    _tj = api._read_path(Path(_f), historical=True)
                    _ths2.append(round(float(_tj.get("temp", 0)), 1))
                except Exception as _source_error:
                    api._record_failure('market.live_timing_dash', _source_error)
                    continue
            if _ths2:
                out["temp_hist"] = _ths2
        except Exception as _source_error:
            api._record_failure('market.live_timing_dash', _source_error)
            pass
        try:
            _sd = "data/factorpool/output"
            _whs = []
            for _f in sorted(glob.glob(_sd + "/market_snapshot_ext_*.json"),
                             key=os.path.getmtime):
                try:
                    _wj = api._read_path(Path(_f), historical=True)
                    if _wj.get("width5") is not None:
                        _whs.append(round(float(_wj["width5"]), 3))
                except Exception as _source_error:
                    api._record_failure('market.live_timing_dash', _source_error)
                    continue
            if _whs:
                out["width_hist"] = _whs
        except Exception as _source_error:
            api._record_failure('market.live_timing_dash', _source_error)
            pass
        try:
            _sd = "data/factorpool/output"
            _chs = []
            for _f in sorted(glob.glob(_sd + "/crowding_*.json"),
                             key=os.path.getmtime):
                try:
                    _cj = api._read_path(Path(_f), historical=True)
                    if _cj.get("crowding_pctile_252") is not None:
                        _chs.append(round(float(_cj["crowding_pctile_252"]), 4))
                except Exception as _source_error:
                    api._record_failure('market.live_timing_dash', _source_error)
                    continue
            if _chs:
                out["crowd_hist"] = _chs
        except Exception as _source_error:
            api._record_failure('market.live_timing_dash', _source_error)
            pass
        try:
            _sd = "data/factorpool/output"
            _tf = sorted(glob.glob(_sd + "/market_emotion_temp*.json"),
                         key=os.path.getmtime)
            if _tf:
                _tjj = api._read_path(Path(_tf[-1]))
                out["temp_components"] = _tjj.get("components", {})
                out["temp_zone"] = _tjj.get("zone", "")
        except Exception as _source_error:
            api._record_failure('market.live_timing_dash', _source_error)
            pass
        # 3) 日历窗口 + 未来预告（H16/H17）
        try:
            from data.calendar_hook import get_window, upcoming
            out["cal_win"] = get_window()
            out["cal_upcoming"] = upcoming(horizon_days=90)
        except Exception as _source_error:
            api._record_failure('market.live_timing_dash', _source_error)
            pass
        # Same configured month rule and content date as the scanner.
        from data.calendar_scoring import month_effect
        out["cal_month"] = month_effect((out.get("timing") or {}).get("date"))
        # 5) 拥挤度/温度（外包 crowding 最新 + 快照温度）
        try:
            _cf = sorted(glob.glob("data/factorpool/output/crowding_*.json"),
                         key=os.path.getmtime)
            if _cf:
                _cd = api._read_path(Path(_cf[-1]))
                out["crowding"] = {
                    "mkt": _cd.get("crowding_mkt"), "pctile": _cd.get("crowding_pctile_252"),
                    "zone": _cd.get("zone"), "n_crowded": _cd.get("n_crowded_stocks"),
                    "date": _cd.get("date"),
                }
        except Exception as _source_error:
            api._record_failure('market.live_timing_dash', _source_error)
            pass
        # 6) ★2026-08-13 跨日评分走势（timing_history 每日归档——"择时动起来"数据源）
        try:
            _th = sorted(glob.glob(str(api.BASE / "logs" / "timing_history_*.json")),
                         key=os.path.getmtime)
            if _th:
                _thd = api._read_path(Path(_th[-1]), historical=True)
                out["score_series"] = _thd.get("score_series", [])
                out["score_days"] = _thd.get("days", [])
                out["level_series"] = _thd.get("level_series", [])
        except Exception as _source_error:
            api._record_failure('market.live_timing_dash', _source_error)
            pass
        api._td_cache.update({"ts": _now, "data": out, "ver": _ver})
        return out
    except Exception as e:
        api._record_failure('market.live_timing_dash', e)
        return {"ok": False, "error": str(e)[:120]}


def _is_market_open(api) -> bool:
    """A 股交易时段判定（工作日 + 9:30-11:30 / 13:00-15:00）。
    节假日（工作日但不交易）不精确，仅用于前端「交易中/已收盘」展示。"""
    import datetime as _dt
    _now = _dt.datetime.now()
    if _now.weekday() >= 5:
        return False
    _t = _now.hour * 60 + _now.minute
    return (9 * 60 + 30 <= _t <= 11 * 60 + 30) or (13 * 60 <= _t <= 15 * 60)


# Cache coordination is process-local; provider calls run in a killable child.
import copy
import threading
_REALTIME_LOCK = threading.Lock()


def _realtime_settings():
    from data.config import load_config
    cfg = load_config("market_runtime", strict=True)["realtime"]
    for key in ("cache_seconds", "failure_backoff_seconds", "timeout_seconds", "max_snapshot_age_seconds", "future_tolerance_seconds", "minimum_sample", "leaders", "near_limit_pct"):
        if isinstance(cfg[key], bool) or not 0 < float(cfg[key]) < float("inf"):
            raise ValueError("实时行情配置必须为正数: " + key)
    return cfg


def _fetch_realtime(api, cfg):
    """A hard deadline covers DNS, connection and provider pagination."""
    import subprocess
    import signal
    process = subprocess.Popen([sys.executable, "-B", "-m", "deck.services.realtime_worker"],
                               cwd=api.BASE, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               start_new_session=(os.name != "nt"))
    try:
        raw, _ = process.communicate(timeout=float(cfg["timeout_seconds"]))
    except subprocess.TimeoutExpired:
        if os.name != "nt":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            process.kill()
        process.communicate()
        raise TimeoutError("实时行情数据源超时")
    if process.returncode:
        raise RuntimeError("实时行情子进程失败")
    out = json.loads(raw)
    if not isinstance(out, dict) or not out.get("ok") or not out.get("quotes"):
        raise ValueError("实时行情快照结构无效")
    return out


def _refresh_realtime(api, cfg):
    try:
        snapshot = _fetch_realtime(api, cfg)
        with _REALTIME_LOCK:
            api._rt_cache.update(ts=time.time(), data=snapshot, err=None, retry_at=0)
    except Exception as exc:
        with _REALTIME_LOCK:
            api._rt_cache.update(err=type(exc).__name__ + ": " + str(exc)[:100],
                                 retry_at=time.time() + float(cfg["failure_backoff_seconds"]))
    finally:
        with _REALTIME_LOCK:
            api._rt_cache["refreshing"] = False


def live_realtime(api) -> dict:
    """Serve immediately with one background refresh and failure backoff.

    Expired snapshots are explicitly stale until a refresh succeeds. Closed
    sessions never initiate provider calls, and shared cache data is not mutated
    by per-request provenance decorators.
    """
    market_open = api._is_market_open()
    try:
        cfg = _realtime_settings()
    except Exception as exc:
        api._record_failure('market.live_realtime.config', exc)
        return {"ok": False, "market_open": market_open, "error": "实时行情配置不可用"}
    now = time.time()
    with _REALTIME_LOCK:
        cache = api._rt_cache
        fresh = cache.get("data") is not None and now - cache.get("ts", 0) < float(cfg["cache_seconds"])
        if market_open and not fresh and not cache.get("refreshing") and now >= cache.get("retry_at", 0):
            cache["refreshing"] = True
            try:
                threading.Thread(target=_refresh_realtime, args=(api, cfg), daemon=True, name="realtime-refresh").start()
            except Exception:
                cache["refreshing"] = False
                raise
        out = copy.deepcopy(cache.get("data")) or {"ok": False, "source": "sina_realtime"}
        age = out.get("source_age_seconds")
        if isinstance(age, (int, float)):
            age += max(0, now - cache.get("ts", now))
            out["source_age_seconds"] = round(age, 1)
        provider_stale = isinstance(age, (int, float)) and (age > float(cfg["max_snapshot_age_seconds"])
                                                          or age < -float(cfg["future_tolerance_seconds"]))
        out.update(market_open=market_open, refreshing=bool(cache.get("refreshing")),
                   stale=bool(out.get("stale")) or provider_stale or not fresh or not market_open,
                   cache_age_seconds=max(0, round(now - cache.get("ts", now), 1)),
                   retry_after_seconds=max(0, round(cache.get("retry_at", 0) - now, 1)))
        if cache.get("err"):
            out["error"] = cache["err"]
    if out.get("error"):
        api._record_failure('market.live_realtime', RuntimeError(out["error"]))
    return out


def live_wufu_rotation(api) -> dict:
    """★2026-08-16 五福轮动门户摆件：9 只全球 ETF 代理池常态动量面板（常显，不依赖弱市）
    + 弱市防守建议（读 global_rotation.json 合并）。"""
    out = {"ok": True, "date": "", "assets": [], "a_share_weak": None, "weak_vote": None,
           "defensive": None}
    try:
        import sys as _sys
        from pathlib import Path as _P
        _BASE = _P(api.__file__).resolve().parent.parent
        if str(_BASE) not in _sys.path:
            _sys.path.insert(0, str(_BASE))
        from factors.policy.global_rotation import widget
        w = widget()
        out.update({"date": w["date"], "assets": w["assets"]})
    except Exception as _e:
        api._record_failure('market.live_wufu_rotation', _e)
        out["error"] = str(_e)[:200]
    # 弱市防守建议（global_rotation.json）
    try:
        _gr = _BASE / "output" / "global_rotation.json"
        if _gr.exists():
            import json as _j
            g = api._read_path(_gr)
            out["a_share_weak"] = bool(g.get("a_share_weak"))
            out["weak_vote"] = g.get("weak_vote")
            out["defensive"] = g.get("global_rotation")
            out["date"] = g.get("date") or out["date"]
    except Exception as _source_error:
        api._record_failure('market.live_wufu_rotation', _source_error)
        pass
    return out
