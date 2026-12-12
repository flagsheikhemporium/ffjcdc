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

def live_alerts(api) -> dict:
    """★2026-08-11 百轮#41：全局预警中心——聚合需要人注意的信号
    止盈触发 / 止损临近触发 / 择时不适合 / 组合风控告警 / 数据断链
    ★2026-08-12 #150 性能：数据源 mtime 版本缓存（原每次 2.3s → 命中 5ms）"""
    import glob as _g
    import os as _os
    from pathlib import Path as _P
    _now = time.time()
    _ver = api._bars_version()
    if api._alrt_cache["data"] is not None and api._alrt_cache.get("ver") == _ver \
            and _now - api._alrt_cache["ts"] < 120:
        return api._alrt_cache["data"]
    alerts = []

    def _latest(pat, sub):
        fs = sorted([_P(p) for p in _g.glob(str(api.BASE / sub / pat))], key=lambda x: x.stat().st_mtime)
        return fs[-1] if fs else None

    # 1) 止盈触发
    _tp = _latest("take_profit_signals_*.json", "logs")
    if _tp:
        try:
            tp = api._read_path(_tp)
            for a in (tp.get("alerts") or []):
                alerts.append({"level": "high", "cat": "止盈",
                               "msg": f"{a.get('code')} {a.get('name','')} 触发止盈（{a.get('type','')}）",
                               "code": a.get("code")})
        except Exception as _source_error:
            api._record_failure('monitoring.live_alerts', _source_error)
            pass
    # ★2026-08-16 止损预警条整体删除（已触发/接近，用户要求）
    # 3) 择时不适合
    _tm = _latest("timing_system_*.json", "output")
    if _tm:
        try:
            tm = api._read_path(_tm)
            if "不适合" in str(tm.get("level", "")):
                alerts.append({"level": "high", "cat": "择时",
                               "msg": f"市场择时判定不适合买入（{tm.get('score')} 分）"})
            elif "谨慎" in str(tm.get("level", "")):
                alerts.append({"level": "mid", "cat": "择时",
                               "msg": f"市场择时谨慎买入（{tm.get('score')} 分）"})
        except Exception as _source_error:
            api._record_failure('monitoring.live_alerts', _source_error)
            pass
    # 4) 组合风控告警
    _pr = _latest("position_risk_*.json", "report")
    if _pr:
        try:
            pr = api._read_path(_pr)
            fl = pr.get("flags") or {}
            if fl.get("industry_high"):
                pct = pr.get("concentration_industry")
                alerts.append({"level": "mid", "cat": "风控",
                               "msg": f"单行业超限 {pr.get('top_industry','')}"
                                      + (f" {float(pct)*100:.0f}%" if isinstance(pct, (int, float)) else "")})
            if fl.get("high_corr"):
                alerts.append({"level": "mid", "cat": "风控", "msg": "组合高相关（伪分散）"})
            if fl.get("deep_drawdown"):
                alerts.append({"level": "mid", "cat": "风控",
                               "msg": f"{fl.get('deep_drawdown')} 只持仓深回撤（-60日>阈值）"})
        except Exception as _source_error:
            api._record_failure('monitoring.live_alerts', _source_error)
            pass
    # 5) 数据断链（决策链非绿）——★#392 supplier-lag（note 含"内容滞后/供应商"）不算断链（竞价信号供应商缺口非系统故障）
    try:
        chain = api.live_chain().get("chain", [])
        for n in chain:
            if not n.get("ok") and not ("内容滞后" in (n.get("note") or "") or "供应商" in (n.get("note") or "")):
                alerts.append({"level": "high", "cat": "数据",
                               "msg": f"{n['name']} 数据断链（{n.get('file') or '无文件'}）"})
    except Exception as _source_error:
        api._record_failure('monitoring.live_alerts', _source_error)
        pass
    # 6) 因子池面板质量（★百轮#70：08-11 真发生过——daily CSV 五强 rank 缺失自动回退旧文件）
    try:
        import pandas as _pd
        _F5 = ("turn_mid_prox", "sentiment", "turnover", "reversal20", "lowvol")
        # ★2026-08-12 百轮后#130：mtime 排序（#124 同款免疫——文件名排序会选中半成品 v2 文件
        #   五强 2/5 导致误报"面板退化"；与 scan.py _best_daily_file 语义对齐）
        _fs = sorted(_g.glob("data/factorpool/output/daily_scores/daily_*.csv"),
                     key=lambda p: _P(p).stat().st_mtime)
        if _fs:
            # ★2026-08-12 百轮后#130：nrows=3000 采样误判（#101 同款——新面板 turn 类列头部缺失
            #   但全列非空率 1.0 → 五强误判 2/5 假预警）→ 全量判定（5816 行可接受）
            _df = _pd.read_csv(_fs[-1])
            _ok5 = sum(1 for f in _F5 if f"{f}_rank" in _df.columns
                       and _df[f"{f}_rank"].notna().mean() >= 0.5)
            if _ok5 < 4:
                alerts.append({"level": "high", "cat": "数据",
                               "msg": f"因子池面板退化（{_P(_fs[-1]).name} 五强仅 {_ok5}/5 列可用）→ 已回退旧文件"})
            # ★2026-08-15 覆盖率告警（08-14 案例：turnover_rank 58% 静默通过 0.5 门槛 → 五强共识降级、候选宇宙收窄）
            #   五强任一因子覆盖 <75% → 门户 mid 告警，决策链使用者可见而非静默降级
            _cov_low = []
            for _f5 in _F5:
                _c = f"{_f5}_rank"
                if _c in _df.columns:
                    _cov = float(_df[_c].notna().mean())
                    if _cov < 0.75:
                        _cov_low.append(f"{_f5} {_cov*100:.0f}%")
            if _cov_low:
                alerts.append({"level": "mid", "cat": "数据",
                               "msg": f"因子池五强覆盖偏低：{'、'.join(_cov_low)}（<75% → 决策链共识降级，待外包重生成）"})
        for _pat, _label, _dir in (("market_snapshot_ext*.json", "市场快照", None),
                                   ("market_emotion_temp*.json", "情绪温度计", None),
                                   ("risk_multiplier_*.json", "FRC 风控系数", "risk")):
            _sd = "data/factorpool/output"
            _base = (_P(_sd).parent / _dir) if _dir else _P(_sd)   # risk 在 因子池/risk/（output 的父级）
            if not _g.glob(str(_base / _pat)) and not _g.glob(_sd + "/" + _pat):
                alerts.append({"level": "mid", "cat": "数据", "msg": f"外包 {_label} 缺失（择时/风控降级 bars 兜底）"})
    except Exception as _source_error:
        api._record_failure('monitoring.live_alerts', _source_error)
        pass
    # 7) 日历窗口（H16/H17 实证，★百轮#70）
    try:
        from data.calendar_hook import get_window, upcoming
        _cw = get_window()
        if _cw:
            alerts.append({"level": "mid" if _cw["bonus"] < 0 else "ok", "cat": "日历",
                           "msg": f"{_cw['label']}（{'减分' if _cw['bonus']<0 else '加分'} {_cw['bonus']}，{_cw['evidence']}）"})
        else:
            for _up in upcoming(horizon_days=7):
                alerts.append({"level": "ok", "cat": "日历",
                               "msg": f"{_up['days_to']} 天后 {_up['label']}（{'+' if _up['bonus']>=0 else ''}{_up['bonus']} 分）"})
    except Exception as _source_error:
        api._record_failure('monitoring.live_alerts', _source_error)
        pass
    # 8) FRC 因子风控生效（★百轮#70）
    try:
        # ★2026-08-14 #434：取「因子数最多」而非文件名最新（#268 同款——外包 --only 增量
        #   重算覆盖主文件，文件名最新可能是残缺 5 因子版；与 scan.py load_risk_multiplier 对齐）
        _rmfs = sorted(_g.glob("data/factorpool/risk/risk_multiplier_*.json"),
                       key=lambda x: _os.path.getmtime(x))
        if _rmfs:
            _rm, _best_n = None, -1
            for _rp in _rmfs:
                try:
                    _d = api._read_path(_P(_rp))
                    _f = _d.get("factors", {})
                    _n_eff = sum(1 for v in _f.values() if isinstance(v, dict) and "eff" in v)
                    if _n_eff > _best_n:
                        _rm, _best_n = _d, _n_eff
                except Exception as _source_error:
                    api._record_failure('monitoring.live_alerts', _source_error)
                    continue
            if _rm is None:
                _rm = api._read_path(_P(_rmfs[-1]))
            _facs = _rm.get("factors", {})
            _n0 = sum(1 for v in _facs.values() if v.get("eff", 1) == 0)
            _nlt = sum(1 for v in _facs.values() if 0 < v.get("eff", 1) < 1)
            _tot = len(_facs)
            if _tot and (_n0 + _nlt) / _tot >= 0.30:
                alerts.append({"level": "mid", "cat": "风控",
                               "msg": f"FRC 因子风控生效中（{_n0} 禁用/{_nlt} 降权，共 {_tot} 因子）"})
    except Exception as _source_error:
        api._record_failure('monitoring.live_alerts', _source_error)
        pass
    # 9) 大小盘分化（H27，★百轮#70）
    try:
        _snfs = sorted(_g.glob("data/factorpool/output/market_snapshot_ext*.json"),
                       key=lambda x: _os.path.getmtime(x))
        if _snfs:
            _sp = api._read_path(_P(_snfs[-1]))
            _dv = _sp.get("divergence_60")
            _m60 = _sp.get("mkt_mom60")
            if _dv is not None and abs(float(_dv)) >= 0.095:
                alerts.append({"level": "mid", "cat": "风控",
                               "msg": f"大小盘分化 {abs(float(_dv))*100:.0f}pp（等权 {float(_m60)*100:+.1f}%）——结构性行情，注意风格"})
    except Exception as _source_error:
        api._record_failure('monitoring.live_alerts', _source_error)
        pass
    # 10) 强因子直通极强（≥6 家族，机会参考——★百轮#70）
    try:
        _sh = api.live_strong_hits()
        if _sh.get("ok") and _sh.get("n_extreme"):
            alerts.append({"level": "ok", "cat": "机会",
                           "msg": f"强因子直通极强 {_sh['n_extreme']} 只（≥6 家族独立证据，见机会池💪直通榜）"})
    except Exception as _source_error:
        api._record_failure('monitoring.live_alerts', _source_error)
        pass
    # 11) 健康扫描与简报同源，按报告时间标注过期，保留历史失败明细。
    try:
        from data.health_report import health_summary
        alerts.extend(health_summary(base=api.BASE)["alerts"])
    except Exception as _source_error:
        api._record_failure('monitoring.live_alerts', _source_error)
        pass
    # 12) ★类型降权提示（2026-08-12 百轮#89/#93：实盘归因 → 触发建议——数据驱动决策）
    try:
        _vw = api.live_validation().get("diagnosis") or {}
        for _dw in (_vw.get("down_warn") or [])[:3]:
            _rs = _dw.get("reason", "低于基准")
            alerts.append({"level": "mid", "cat": "类型",
                           "msg": f"⚠️ {_dw.get('text')} {_rs} → 降权提示（Pitch 中该类型审批从严）"})
    except Exception as _source_error:
        api._record_failure('monitoring.live_alerts', _source_error)
        pass
    # ★2026-08-12 十轮#175：管道健康告警（data/pipeline_health.py 落盘——每日信号/机会池等
    #   产物超过阈值未更新 → high 告警，防管道静默中断无人知，如 18:30 exit=143 案例）
    try:
        _phf = sorted(_g.glob(str(api.BASE / "logs" / "pipeline_health_*.json")),
                      key=os.path.getmtime)
        if _phf:
            _ph = api._read_path(_P(_phf[-1]))
            for _pa in (_ph.get("alerts") or []):
                alerts.append({"level": _pa.get("level", "mid"), "cat": _pa.get("cat", "管道"),
                               "msg": _pa.get("msg", "")})
    except Exception as _source_error:
        api._record_failure('monitoring.live_alerts', _source_error)
        pass
    alerts.sort(key=lambda x: {"high": 0, "mid": 1, "ok": 2}.get(x.get("level"), 2))
    _out = {
        "ok": True,
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "n": len(alerts),
        "n_high": sum(1 for a in alerts if a.get("level") == "high"),
        "n_mid": sum(1 for a in alerts if a.get("level") == "mid"),
        "alerts": alerts,
    }
    api._alrt_cache.update({"ts": _now, "data": _out, "ver": _ver})
    return _out


def live_brief(api) -> dict:
    """★2026-08-11 百轮#52：每日操作简报——择时/待审批/止损/止盈/组合风险 5 项聚合
    "今天该做什么"一屏结论（actions 页顶部 + 门户）"""
    import glob as _g
    import os as _os
    from pathlib import Path as _P
    def _latest(pat, sub):
        fs = sorted([_P(p) for p in _g.glob(str(api.BASE / sub / pat))], key=lambda x: x.stat().st_mtime)
        return fs[-1] if fs else None

    items = []
    # 1) 择时
    _tm = _latest("timing_system_*.json", "output")
    if _tm:
        try:
            tm = api._read_path(_tm)
            items.append({"cat": "择时", "level": "high" if "不适合" in str(tm.get("level", "")) else
                          ("mid" if "谨慎" in str(tm.get("level", "")) else "ok"),
                          "msg": f"市场择时 {tm.get('level')}（{tm.get('score')} 分）"})
        except Exception as _source_error:
            api._record_failure('monitoring.live_brief', _source_error)
            pass
    # 1.5) 日历窗口（H16/H17 实证，2026-08-11 百轮#65 接入）
    try:
        from data.calendar_hook import get_window, upcoming
        _cw = get_window()
        if _cw:
            _lv = "mid" if _cw["bonus"] < 0 else "ok"
            items.append({"cat": "日历窗口", "level": _lv,
                          "msg": f"📅{_cw['label']}（{_cw['start']}~{_cw['end']}，全局 {'+' if _cw['bonus']>=0 else ''}{_cw['bonus']} 分，{_cw['evidence']}）"})
        else:
            for _up in upcoming(horizon_days=14):
                items.append({"cat": "日历窗口", "level": "ok",
                              "msg": f"⏳{_up['days_to']} 天后进入 {_up['label']}（{'+' if _up['bonus']>=0 else ''}{_up['bonus']} 分）"})
    except Exception as _source_error:
        api._record_failure('monitoring.live_brief', _source_error)
        pass
    # 1.6) 大小盘分化度（H27，2026-08-11 百轮#65 接入；|divergence|>10pp 降档提示）
    try:
        _snap = None
        for _sd in ("data/factorpool/output",
                    "data/factorpool/output/daily_scores"):
            _fs = sorted([_P(p) for p in _g.glob(_sd + "/market_snapshot_ext*.json")],
                         key=lambda x: x.stat().st_mtime)
            if _fs:
                _snap = _fs[-1]
                break
        if _snap:
            sp = api._read_path(_snap)
            dv = sp.get("divergence_60")
            if dv is not None:
                dvpp = abs(float(dv)) * 100
                m60 = sp.get("mkt_mom60")
                if dvpp >= 10:
                    items.append({"cat": "大小盘分化", "level": "mid",
                                  "msg": f"⚠分化 {dvpp:.0f}pp（等权 {m60*100:+.1f}%）——>10pp 建议降档观察"})
                elif dvpp >= 5:
                    items.append({"cat": "大小盘分化", "level": "ok",
                                  "msg": f"分化 {dvpp:.0f}pp（等权 {m60*100:+.1f}%）——结构性行情，注意风格"})
    except Exception as _source_error:
        api._record_failure('monitoring.live_brief', _source_error)
        pass
    # 1.7) 健康状态来自扫描报告；历史失败不能充当当前接口故障。
    try:
        from data.health_report import health_summary
        hs = health_summary(base=api.BASE)
        items.append({"cat": "系统健康", "level": hs["level"], "msg": hs["msg"],
                      "scan_ts": hs["ts"], "stale": hs["stale"]})
    except Exception as _source_error:
        api._record_failure('monitoring.live_brief', _source_error)
        pass
    # 1.8) T+5 批次就绪（★百轮#84：#80 预研落地——08-14 首批）
    try:
        _v = api.live_validation()
        if _v.get("ok") and _v.get("t5_first_due"):
            _d = _v.get("t5_first_due_days")
            items.append({"cat": "验证进度", "level": "ok",
                          "msg": f"T+5 首批 {_v['t5_first_due']} 就绪" + (f"（还有 {_d} 天，{_v['batches'][0]['n']} 只）" if _d and _d > 0 and _v.get('batches') else "已到期可验证")})
    except Exception as _source_error:
        api._record_failure('monitoring.live_brief', _source_error)
        pass
    # 1.9) 类型降权 + 审批指引（★百轮#94：长短线实盘偏弱类型 → 今日审批从严）
    try:
        _dg = (api.live_validation().get("diagnosis") or {})
        _dw = _dg.get("down_warn") or []
        if _dw:
            _labels = "、".join(x["label"] for x in _dw)
            items.append({"cat": "类型降权", "level": "mid",
                          "msg": f"{len(_dw)} 类降权提示：{_labels} 实盘偏弱 → 审批从严（卡片带 🔻 标记）"})
            # 审批指引：可关注类型 = 有实盘样本且非降权（value/quality_gap 等观察级）
            _ok_ty = [t["label"] for t in _dg.get("by_type", [])
                      if t["action"] not in ("降权提示", "降权候选") and t["n"] >= 3]
            if _ok_ty:
                items.append({"cat": "审批指引", "level": "ok",
                              "msg": f"实盘健康类型：{'、'.join(_ok_ty)}（正常路径审批）——revalue/短线情绪从严"})
            else:
                items.append({"cat": "审批指引", "level": "mid",
                              "msg": "当前所有有实盘样本的类型均处降权/观察——宁缺毋滥，仅质量折价等新样本类型可审"})
    except Exception as _source_error:
        api._record_failure('monitoring.live_brief', _source_error)
        pass
    # ★2026-08-16「待审批」提示卡片整体删除（用户要求，与止损条同处理）
    # ★2026-08-16 止损提示条整体删除（含已触发/接近止损，用户要求）
    # 4) 止盈
    _tp = _latest("take_profit_signals_*.json", "logs")
    n_tp = 0
    if _tp:
        try:
            for p in api._read_path(_tp).get("positions", []):
                if any(s.get("type") in ("target", "pullback", "time") for s in p.get("signals", [])):
                    n_tp += 1
        except Exception as _source_error:
            api._record_failure('monitoring.live_brief', _source_error)
            pass
    if n_tp:
        items.append({"cat": "止盈", "level": "mid", "msg": f"{n_tp} 只触发止盈信号"})
    # 5) 组合风险
    _pr = _latest("position_risk_*.json", "report")
    if _pr:
        try:
            pr = api._read_path(_pr)
            fl = pr.get("flags") or {}
            risk_msgs = []
            if fl.get("industry_high"):
                risk_msgs.append(f"单行业超限 {pr.get('top_industry','')}")
            if fl.get("high_corr"):
                risk_msgs.append("组合高相关")
            if fl.get("deep_drawdown"):
                risk_msgs.append(f"{fl.get('deep_drawdown')} 只深回撤")
            if risk_msgs:
                items.append({"cat": "组合风险", "level": "mid", "msg": "、".join(risk_msgs)})
        except Exception as _source_error:
            api._record_failure('monitoring.live_brief', _source_error)
            pass
    items.sort(key=lambda x: {"high": 0, "mid": 1, "ok": 2}.get(x.get("level"), 2))
    return {"ok": True, "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "n": len(items), "n_high": sum(1 for i in items if i["level"] == "high"),
            "items": items}


def _minute_node(api) -> dict:
    """★#341 分钟数据环节自检（修复"花架子"）：如实反映 5 分钟因子 + 1 分钟因子状态
    - 5 分钟因子：kline5m_factors.parquet（baostock 当日管道，覆盖至最新交易日）
    - 1 分钟因子：intraday_factors_v2.parquet（数据交付，滞后 3-5 天）
    ★关键：内容日期检查（读 parquet date max，10min 缓存）——只靠 mtime 会误判"文件新鲜但内容滞后"（#123 竞价信号教训）
    旧实现检查 incr_parquet/*.parquet（08-10 的 1 分钟原始数据）已过时，分钟因子早已落盘到根目录。"""
    from pathlib import Path as _P
    _md = "data/minute"
    _k5 = _P(_md) / "kline5m_factors.parquet"
    _i1 = _P(_md) / "intraday_factors_v2.parquet"
    # 最新交易日（完整交易日门槛 ≥4000 只，双库合并——与 live_chain 同基准）
    _latest_td = None
    try:
        from data.cache import DailyCache
        _latest_td = str(DailyCache(read_only=True).latest_trade_date() or "") or None
    except Exception as _source_error:
        api._record_failure('monitoring._minute_node', _source_error)
        pass
    # 内容日期缓存（10min）；★#347 性能：pyarrow 读 parquet statistics 秒级（0.1s），
    #   替代 pandas read_parquet 全读单列（689w/1443w 行 → 3.3s）——门户冷启动 6s 主凶
    _now = time.time()
    if _now - api._minute_meta_cache["ts"] < 600:
        _k5cov, _i1cov = api._minute_meta_cache["k5"], api._minute_meta_cache["i1"]
    else:
        _k5cov, _i1cov = "", ""

        def _parquet_max_date(path):
            try:
                import pyarrow.parquet as _pq
                _pf = _pq.ParquetFile(str(path))
                _md = _pf.metadata
                # ★#358 只扫最后一个 row group（date 按时间升序分块，最大值在最后一块），
                #   避免遍历全部 row group（172MB 全市场 5min 因子有数百 row group → 2.4s 慢点）
                _date_col = None
                for _j in range(_md.schema.num_columns if hasattr(_md.schema, 'num_columns') else 0):
                    if _md.schema.column(_j).name == "date":
                        _date_col = _j
                        break
                if _date_col is None:
                    # 回退：从 row group 0 的列名找
                    _rg0 = _md.row_group(0)
                    for _j in range(_rg0.num_columns):
                        if _rg0.column(_j).path_in_schema == "date":
                            _date_col = _j
                            break
                _last_rg = _md.row_group(_md.num_row_groups - 1)
                if _date_col is not None and _date_col < _last_rg.num_columns:
                    _col = _last_rg.column(_date_col)
                    if _col.statistics and _col.statistics.max is not None:
                        return str(_col.statistics.max)
                # 兜底：全扫（极少触发）
                _maxes = []
                for _i in range(_md.num_row_groups):
                    _rg = _md.row_group(_i)
                    for _j in range(_rg.num_columns):
                        _col = _rg.column(_j)
                        if _col.path_in_schema == "date" and _col.statistics and _col.statistics.max is not None:
                            _maxes.append(str(_col.statistics.max))
                return max(_maxes) if _maxes else ""
            except Exception as _source_error:
                api._record_failure('monitoring._minute_node', _source_error)
                return ""
        try:
            if _k5.exists():
                _k5cov = _parquet_max_date(_k5)
            if _i1.exists():
                _i1cov = _parquet_max_date(_i1)
            api._minute_meta_cache.update({"ts": _now, "k5": _k5cov, "i1": _i1cov})
        except Exception as _source_error:
            api._record_failure('monitoring._minute_node', _source_error)
            pass
    # 统一日期格式（8 位 YYYYMMDD → YYYY-MM-DD，与 bars.db / DailyCache 对齐比较）
    def _fmt8(s):
        s = str(s or "")
        return f"{s[:4]}-{s[4:6]}-{s[6:]}" if len(s) == 8 and s.isdigit() else s
    _k5cov, _i1cov = _fmt8(_k5cov), _fmt8(_i1cov)
    _note, _ok, _age = [], False, None
    if _k5.exists():
        _age = round((datetime.now().timestamp() - os.path.getmtime(_k5)) / 3600, 1)
        _ok5 = bool(_k5cov) and (not _latest_td or _k5cov >= _latest_td)
        _ok = _ok5
        _note.append(("5m因子至%s（当日✓）" % _k5cov) if _ok5
                     else ("5m因子至%s（最新交易日%s，滞后）" % (_k5cov, _latest_td)))
    else:
        _note.append("5m因子缺失")
    if _i1.exists():
        _note.append(("1m因子至%s（数据，滞后3-5天）" % _i1cov) if _i1cov else "1m因子（数据）")
    else:
        _note.append("1m因子缺失")
    if not (_k5.exists() and _i1.exists()):
        # ★2026-09-09 修复：分钟因子 parquet 完全缺失 = 供应商分钟数据未交付（外部缺口），
        #   带"供应商"关键词 → check_consistency/verify_day_pipeline 按 #381 口径不计硬故障
        _note.append("（供应商分钟数据未交付）")
    return {"name": "分钟数据", "ok": _ok, "age_h": _age,
            "file": _k5.name if _k5.exists() else None,
            "date": _k5cov,
            "note": "；".join(_note)}


def _extract_content_date(api, name: str, data) -> str:
    """★#345 从各环节 JSON 提取「数据内容日期」（YYYY-MM-DD）——判断数据是否覆盖到最新交易日。
    各环节字段：date / pool_date（数据日）；updated_at / ts / generated_at（生成时间，取日期）。
    竞价信号顶层 keys 是 8 位日期（如 20260506）。"""
    if not isinstance(data, dict):
        return ""
    try:
        if name == "竞价信号":
            keys = [k for k in data.keys() if isinstance(k, str) and k.isdigit() and len(k) == 8]
            if keys:
                m = max(keys)
                return f"{m[:4]}-{m[4:6]}-{m[6:]}"
            return ""
        for k in ("date", "pool_date", "updated_at", "ts", "generated_at"):
            v = data.get(k)
            if isinstance(v, str) and len(v) >= 10:
                return v[:10]
    except Exception as _source_error:
        api._record_failure('monitoring._extract_content_date', _source_error)
        pass
    return ""


def live_chain(api) -> dict:
    """★2026-08-11 百轮#16 决策链状态：数据管道 → 各环节最新数据日期/新鲜度（一条链看全系统）
    环节：观察池 → 择时 → 今日信号 → 机会池 → Pitch 长线/短线 → 持仓 → 止盈 → 风控 → 远期池
    ★2026-08-12 #150 性能：数据源 mtime 版本缓存（原每次 1.9s → 命中 5ms）
    ★#345 改造：每环节返回「数据内容日期 date」，对照最新交易日 latest_td 判定是否覆盖到最新
    （原只返回 age_h 文件新鲜度，用户点开看到"几小时前"无法判断数据到底新不新）"""
    import glob as _g
    import os as _os
    from pathlib import Path as _P
    _now = time.time()
    _ver = api._bars_version()
    if api._chain_cache["data"] is not None and api._chain_cache.get("ver") == _ver \
            and _now - api._chain_cache["ts"] < 120:
        return api._chain_cache["data"]
    # ★#345 最新交易日（完整交易日门槛 ≥4000 只，双库合并）——统一各环节对照基准
    _latest_td = ""
    try:
        from data.cache import DailyCache
        _latest_td = str(DailyCache(read_only=True).latest_trade_date() or "")
    except Exception as _source_error:
        api._record_failure('monitoring.live_chain', _source_error)
        pass
    CHAIN = [
        ("观察池", "output", "pool_layers_*.json"),
        ("新择时", "output", "timing_system_*.json"),
        ("今日信号", "output", "daily_signal_*.json"),
        ("竞价信号", "logs", "auction_signal_*.json"),
        ("机会池", "logs", "opp_pool_*.json"),
        ("Pitch 长线", "logs", "pitch_v2_*.json"),
        ("Pitch 短线", "logs", "tech_pitch_*.json"),
        ("持仓", "logs", "portfolio_*.json"),
        ("止盈引擎", "logs", "take_profit_signals_*.json"),
        ("风控", "logs", "stock_risk_map_*.json"),
        ("远期池", "logs", "pitch_track_pool_*.json"),
        ("实盘裁决", "logs", "pitch_track_pool_*.json"),   # ★2026-08-12 百轮#97：实盘裁决体系（样本+基准双源，pitch_track_pool 主）
    ]
    nodes = []
    for name, sub, pat in CHAIN:
        fs = sorted([_P(p) for p in _g.glob(str(api.BASE / sub / pat))],
                    key=lambda x: x.stat().st_mtime)
        # ★2026-08-11 百轮#57 → ★#341 分钟数据环节（修复：检查根目录分钟因子 parquet，非旧 incr_parquet）
        if name == "远期池":
            try:
                nodes.append(api._minute_node())
            except Exception as _source_error:
                api._record_failure('monitoring.live_chain', _source_error)
                nodes.append({"name": "分钟数据", "ok": False, "age_h": None, "file": None, "date": ""})
        if not fs:
            # ★2026-09-09 修复：文件完全缺失时按两类外部缺口标注（不计硬故障）——
            #   ① 竞价信号：供应商 1 分钟数据未交付（auction_strength 无法产出）
            #   ② 今日信号：★2026-09-10 起 daily_signal 已开源重实现（report/daily_signal.py 随源码
            #     分发），缺文件 = 晚间链该步未运行/失败，属真实异常（不豁免，供管道定位）。
            #   check_consistency/verify_day_pipeline 按 #381 口径识别"供应商/外包未接入"
            #   为外部缺口（非系统断链），避免每晚假红；本地其他环节缺文件仍算硬故障。
            _nd_missing = {"name": name, "ok": False, "age_h": None, "file": None, "date": ""}
            if name == "竞价信号":
                _nd_missing["note"] = "未生成（供应商 1 分钟数据未交付：data/minute 无 incr_parquet/1m_price_zip 数据源）"
            elif name == "今日信号":
                _nd_missing["note"] = "未生成（report/daily_signal.py 本轮未运行或运行失败，检查 18:30/22:00 链日志）"
            nodes.append(_nd_missing)
            continue
        f = fs[-1]
        try:
            mt = _os.path.getmtime(f)
        except Exception as _source_error:
            api._record_failure('monitoring.live_chain', _source_error)
            mt = None
        age_h = round((datetime.now().timestamp() - mt) / 3600, 1) if mt else None
        # ★#345 内容日期（数据覆盖到哪天）；读不到 → 回退文件新鲜度（age_h < 48）
        _cdate = ""
        try:
            _cdate = api._extract_content_date(name, api._read_path(f))
        except Exception as _source_error:
            api._record_failure('monitoring.live_chain', _source_error)
            pass
        if _cdate and _latest_td:
            _ok = _cdate >= _latest_td
        else:
            _ok = age_h is not None and age_h < 48
        _nd = {"name": name, "ok": _ok, "age_h": age_h, "file": f.name, "date": _cdate}
        # ★#123 → #345 竞价信号：内容日期 < 最新交易日 → 明确滞后（1 分钟竞价数据未更新）
        #   ★#381 note 加"供应商"关键词——check_consistency 按"内容滞后/供应商"过滤判定 supplier-lag（非系统断链），
        #   原"1分钟竞价数据未更新"不含关键词被误判 hard failure → 每晚 health_scan 假 ❌
        if name == "竞价信号" and _cdate and _latest_td and _cdate < _latest_td:
            _nd["ok"] = False
            _nd["note"] = f"数据至 {_cdate}，滞后于最新交易日 {_latest_td}（供应商1分钟竞价数据未交付，需数据新版或 Tushare 分钟权限）"
        # ★2026-08-12 百轮#97：实盘裁决环节附降权状态（门户/Pitch 决策链直接看到裁决结论）
        if name == "实盘裁决":
            try:
                _dw = (api.live_validation().get("diagnosis") or {}).get("down_warn") or []
                if _dw:
                    _nd["note"] = f"降权中：{'、'.join(x['label'] for x in _dw)}（{len(_dw)} 类审批从严）"
                    _nd["down_n"] = len(_dw)
                else:
                    _nd["note"] = "无降权类型"
                    _nd["down_n"] = 0
            except Exception as _source_error:
                api._record_failure('monitoring.live_chain', _source_error)
                pass
        nodes.append(_nd)
    _out = {"ok": True, "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "latest_td": _latest_td, "chain": nodes}
    api._chain_cache.update({"ts": _now, "data": _out, "ver": _ver})
    return _out


def live_chain_refresh(api) -> dict:
    """★2026-08-13 #339 决策链实时更新：清决策链 + 门户聚合缓存，强制重扫 13 环节
    （live_chain 只是检查各数据文件 mtime/新鲜度，秒级完成，无副作用）"""
    api._chain_cache["data"] = None
    api._chain_cache["ver"] = None
    api._chain_cache["ts"] = 0.0
    api._pd_cache["data"] = None
    api._pd_cache["ts"] = 0.0
    return api.live_chain()


def _probe_one(api, path: str, port: int = 8787) -> dict:
    import urllib.request as _ur, time as _t
    _st = _t.time()
    try:
        with _ur.urlopen(f"http://127.0.0.1:{port}{path}", timeout=25) as _r:
            _ms = int((_t.time() - _st) * 1000)
            return {"path": path, "status": _r.status, "ms": _ms, "ok": _r.status == 200}
    except Exception as _e:
        api._record_failure('monitoring._probe_one', _e)
        _ms = int((_t.time() - _st) * 1000)
        return {"path": path, "status": 0, "ms": _ms, "ok": False,
                "error": str(_e)[:80]}


def live_endpoints(api, port: int = 8787) -> dict:
    """全部 API 端点状态：先 warm 重端点缓存（避免冷缓存并发挤压误报超时）→
    并发探测 + 120s 缓存。ok_count / total / 每端点 status+ms。
    失败端点保留上次成功状态（stale 标记），避免偶发网络抖动全屏红。"""
    pass  # runtime state belongs to the facade
    import time as _t
    now = _t.time()
    if api._ep_cache["data"] is not None and api._ep_cache.get("port") == port and now - api._ep_cache["ts"] < 120:
        return api._ep_cache["data"]
    # ★2026-08-14 先 warm 重端点（portal_dash/chain/calendar/realtime/alerts 冷缓存重算 3-15s，
    #   若直接并发探测会把"冷启动慢"误报为"接口故障"）
    for _w in (api.live_portal_dash, api.live_chain, api.live_alerts, api.live_calendar):
        try:
            _w()
        except Exception as _source_error:
            api._record_failure('monitoring.live_endpoints', _source_error)
            pass
    try:
        api.live_realtime()   # 新浪快照拉取（60s 缓存命中后 <1ms）
    except Exception as _source_error:
        api._record_failure('monitoring.live_endpoints', _source_error)
        pass
    out = {"ok": True, "ts": datetime.now().strftime("%H:%M:%S"), "port": port,
           "total": len(api._ENDPOINTS), "endpoints": []}
    try:
        from concurrent.futures import ThreadPoolExecutor as _TPE
        with _TPE(max_workers=8) as _ex:
            _results = list(_ex.map(lambda path: _probe_one(api, path, port), api._ENDPOINTS))
        _ok = [r for r in _results if r.get("ok")]
        # 失败端点 → 保留上次状态（若曾有）
        _prev = {e["path"]: e for e in (api._ep_cache["data"] or {}).get("endpoints", [])} if api._ep_cache.get("port") == port else {}
        for _r in _results:
            if not _r.get("ok") and _r["path"] in _prev:
                _r["stale"] = True
                _r["last_ok"] = _prev[_r["path"]].get("ms")
        out["ok_count"] = len(_ok)
        out["fail"] = [_r for _r in _results if not _r.get("ok")]
        out["endpoints"] = _results
        api._ep_cache.update({"ts": now, "data": out, "err": None, "port": port})
    except Exception as _e:
        api._record_failure('monitoring.live_endpoints', _e)
        api._ep_cache["err"] = str(_e)[:120]
        if api._ep_cache["data"] is not None and api._ep_cache.get("port") == port:
            out = dict(api._ep_cache["data"])
            out["stale"] = True
            out["stale_ts"] = datetime.now().strftime("%H:%M:%S")
        else:
            out = {"ok": False, "ts": datetime.now().strftime("%H:%M:%S"),
                   "total": len(api._ENDPOINTS), "ok_count": 0, "endpoints": [],
                   "error": str(_e)[:120]}
    return out
