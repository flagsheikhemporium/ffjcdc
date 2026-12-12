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

def live_factors(api) -> dict:
    """因子池聚合：档案（或最新生成）+ 增强报告 + 拥挤度 + 裁决 + 各文件生成时间"""
    out = {"ok": True, "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "sources": {}}
    # 档案（★F3：glob 时间戳版优先；_2* 排除旧的 _h120/_h20 变体）
    arch_f = api._latest_file("因子档案_2*.json", "output")
    if arch_f:
        try:
            out["archive"] = api._read_path(arch_f)
            out["sources"]["archive"] = time.strftime("%Y-%m-%d %H:%M",
                                                      time.localtime(arch_f.stat().st_mtime))
        except Exception as _source_error:
            api._record_failure('research.live_factors', _source_error)
            pass
    # 增强报告
    enh = api._read("factor_pool_report_enhanced_*.json", "report")
    if enh:
        out["enhanced"] = enh
        ef = api._latest_file("factor_pool_report_enhanced_*.json", "report")
        out["sources"]["enhanced"] = time.strftime("%Y-%m-%d %H:%M",
                                                   time.localtime(ef.stat().st_mtime)) if ef else ""
    # 拥挤度（★F5：glob 时间戳版）
    crowd = api._read("factor_crowding_*.json", "report")
    if crowd:
        out["crowding"] = crowd
    # 裁决
    verdict = api._read("factor_pool_report_verdict_*.json", "report")
    if verdict:
        out["verdict"] = verdict
    # 基本面因子（★F5：glob 时间戳版）
    fund = api._read("fundamental_factor_report_*.json", "report")
    if fund:
        out["fundamental"] = fund
    # 因子池报告（基础版固定名 factor_pool_report.json；enhanced/verdict 由各自 _read 独立读取，
    #   ★#357 勿用宽 glob 会错拿 enhanced/verdict 文件）
    fp = api._read("factor_pool_report.json", "report")
    if fp:
        out["pool"] = fp
    # ★因子池回测全景（外包 60 因子全历史回测，2026-08-10 15:59 → 解析器 factor_pool_backtest.py）
    btf = api._latest_file("factor_pool_backtest_*.json", "report")
    if btf:
        try:
            bt = api._read_path(btf)
            st = bt.get("reports", {}).get("stats", {})
            out["backtest"] = {
                "ts": bt.get("ts", ""),
                "n_reports": st.get("n_reports", 0),
                "n_ok": st.get("n_ok", 0),
                "n_fail": st.get("n_fail", 0),
                "n_mono": st.get("n_mono", 0),
                "n_strong": st.get("n_strong", 0),
                "n_neg": st.get("n_neg", 0),
                "top": [{"factor": r["factor"], "cn": r.get("cn", ""), "icir": r["icir"],
                         "ls_sharpe": r.get("ls_sharpe"), "mono": r.get("mono")}
                        for r in sorted([x for x in bt.get("reports", {}).get("reports", [])
                                         if x.get("ok") and x.get("icir") and abs(x["icir"]) >= 0.5
                                         and x["factor"] not in {u["factor"] for u in bt.get("short_term", {}).get("future_func", [])}],
                                        key=lambda x: -abs(x["icir"]))[:8]],
                "leak": [u["factor"] for u in bt.get("short_term", {}).get("future_func", [])],
                "usable_event": [u["factor"] for u in bt.get("short_term", {}).get("usable", [])],
                "fund_top": [{"factor": r["factor"], "hold": r["hold"], "icir": r["icir"]}
                             for r in bt.get("fundamental", {}).get("top", [])],
                "p2_sharpe": (bt.get("combo", {}).get("p2") or {}).get("main", {}).get("sharpe"),
            }
            out["sources"]["backtest"] = time.strftime("%Y-%m-%d %H:%M",
                                                       time.localtime(btf.stat().st_mtime))
        except Exception as _source_error:
            api._record_failure('research.live_factors', _source_error)
            pass
    return out


def live_audit(api) -> dict:
    """数据审计实时（report/data_audit_report_*.json 最新——时间戳文件名，写保护免疫）"""
    f = api._latest_file("data_audit_report_*.json", "report")
    if f:
        try:
            d = api._read_path(f)
            d["generated_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(f.stat().st_mtime))
            d["file"] = f.name
            return d
        except Exception as _source_error:
            api._record_failure('research.live_audit', _source_error)
            pass
    return {"ok": False, "error": "审计文件缺失"}


def live_validation(api) -> dict:
    """远期收益观察：只用相同交易日期限、相同收益口径的基准作裁决。

    pitch_track 的收益为入池日收盘至第 N 个交易日收盘，并非成交收益。
    基准需在 meta.horizons_sessions 或逐项 horizon_sessions 声明期限，
    并通过 return_basis 声明同一口径；旧月度基准保留来源但不作日度降权。
    """
    import glob as _g
    import os as _os
    import datetime as _dt
    from pathlib import Path as _P
    from collections import defaultdict
    from math import isfinite
    def _latest(pat, sub):
        fs = sorted([_P(p) for p in _g.glob(str(api.BASE / sub / pat))], key=lambda x: x.stat().st_mtime)
        return fs[-1] if fs else None

    entries = []
    _pool = _latest("pitch_track_pool_*.json", "logs")
    if _pool:
        try:
            entries = api._read_path(_pool).get("entries", [])
        except Exception as _source_error:
            api._record_failure('research.live_validation', _source_error)
            entries = []
    _wr = _latest("opportunity_winrates_full_2011_2026.json", "logs")
    _opp = _latest("opp_pool_*.json", "logs")
    from validation.execution_review import artifact_status
    execution_review = artifact_status(api.BASE, _pool)
    # 同期基准更新也必须使旧的不可比/降权缓存失效。
    def _version(path):
        return (str(path), path.stat().st_mtime_ns, path.stat().st_size) if path else None
    _pool_ver = (tuple(_version(path) for path in (_pool, _wr, _opp)),
                 execution_review.get('fingerprint'), execution_review.get('generated_at'),
                 execution_review.get('status'), execution_review.get('reason'),
                 (execution_review.get('progress') or {}).get('done'))
    if api._validation_cache["data"] is not None and api._validation_cache.get("ver") == _pool_ver \
            and time.time() - api._validation_cache["ts"] < 120:
        return api._validation_cache["data"]
    def _number(value):
        if value is None or isinstance(value, bool):
            return None
        try:
            number = float(value)
            return number if isfinite(number) else None
        except (TypeError, ValueError):
            return None

    # 实际（双 horizon）：缺失或坏值不冒充零收益。
    act = {h: defaultdict(list) for h in ("t1", "t5")}
    for e in entries:
        for h in ("t1", "t5"):
            f = e.get("fwd", {}).get(h)
            value = _number(f.get("ret")) if f else None
            if value is not None:
                act[h][e.get("otype", "?")].append(value)
    # 不把旧的 results[otype]['1']（1个月）解释成1个交易日。
    benchmark = {}
    if _wr:
        try:
            benchmark = api._read_path(_wr)
        except Exception as _source_error:
            api._record_failure('research.live_validation', _source_error)
            pass
    benchmark_meta = benchmark.get("meta") or {}
    actual_basis = "entry_close_to_horizon_close"

    def _benchmark_for(ot, horizon):
        sessions = int(horizon[1:])
        declared_sessions = benchmark_meta.get("horizons_sessions") or []
        by_horizon = (benchmark.get("results") or {}).get(ot) or {}
        comparison = {
            "comparable": False, "comparison_status": "missing_benchmark",
            "comparison_note": "缺少同期限基准，仅观察，不据此降权",
            "horizon_sessions": sessions, "return_basis": actual_basis,
            "avg_ret": None, "winrate": None, "n": None,
        }
        if not by_horizon:
            return comparison
        candidates = [v for key, v in by_horizon.items() if isinstance(v, dict) and (
            _number(v.get("horizon_sessions")) == sessions or
            (sessions in declared_sessions and key in (horizon, str(sessions))))]
        if not candidates:
            comparison.update({
                "comparison_status": "horizon_mismatch" if benchmark_meta.get("horizons_months") else "horizon_unknown",
                "comparison_note": "持有期不可比：基准未提供同交易日期限的证据，仅观察，不据此降权",
            })
            return comparison
        # 基准的收益定义也必须与入池日收盘观察口径一致。
        candidates = [v for v in candidates if (v.get("return_basis") or benchmark_meta.get("return_basis")) == actual_basis]
        if not candidates:
            comparison.update({"comparison_status": "return_basis_mismatch",
                               "comparison_note": "收益口径不可比或未声明，仅观察，不据此降权"})
            return comparison
        evidence = next((v for v in candidates if _number(v.get("avg_ret")) is not None and
                         (_number(v.get("n")) or 0) > 0), None)
        if evidence is None:
            comparison.update({"comparison_status": "insufficient_benchmark",
                               "comparison_note": "同期限基准缺少有效样本或均值，仅观察，不据此降权"})
            return comparison
        comparison.update({"comparable": True, "comparison_status": "comparable",
                           "comparison_note": "相同交易日期限、入池日收盘观察口径；不代表成交回测",
                           "avg_ret": _number(evidence.get("avg_ret")),
                           "winrate": _number(evidence.get("winrate")), "n": evidence.get("n")})
        return comparison
    def _horizon_rows(h, hname):
        rows = []
        for ot, vals in sorted(act[h].items()):
            n = len(vals)
            act_avg = sum(vals) / n
            act_win = sum(1 for v in vals if v > 0) / n
            b = _benchmark_for(ot, h)
            b_avg = b.get("avg_ret")
            diff = (act_avg - b_avg) if (b_avg is not None and n >= 3) else None
            rows.append({
                "otype": ot, "n": n,
                "act_avg": round(act_avg, 4), "act_win": round(act_win, 3),
                "bench_avg": round(b_avg, 4) if b_avg is not None else None,
                "bench_win": b.get("winrate"),
                "diff": round(diff, 4) if diff is not None else None,
                "comparable": b["comparable"], "comparison_status": b["comparison_status"],
                "comparison_note": b["comparison_note"], "horizon_sessions": b["horizon_sessions"],
                "return_basis": actual_basis, "bench_n": b["n"],
            })
        rows.sort(key=lambda x: -(x["diff"] if x["diff"] is not None else -9))
        return rows
    # ★#88 实盘 T+1 归因（为什么偏弱——按类型 + 评分段）
    diag = None
    try:
        from collections import defaultdict as _dd
        by_ot = _dd(list); by_score = _dd(list); by_ot_t5 = _dd(list)   # ★#106 加 t5 样本统计
        for e in entries:
            fw = e.get("fwd") or {}
            t1 = fw.get("t1") or {}
            r = _number(t1.get("ret"))
            if r is None:
                continue
            by_ot[e.get("otype", "?")].append(r)
            sc = e.get("score") or 0
            band = "≥90" if sc >= 90 else ("80-90" if sc >= 80 else ("70-80" if sc >= 70 else "<70"))
            by_score[band].append(r)
            # ★#106 T+5 样本（就绪才计入——08-14 首批后自动积累）
            t5 = fw.get("t5") or {}
            t5_ret = _number(t5.get("ret"))
            if t5_ret is not None:
                by_ot_t5[e.get("otype", "?")].append(t5_ret)
        # ★#89 类型触发建议（数据驱动决策规则，宁缺毋滥）：
        #   n<3 → 数据不足（继续观察）；diff 无基准 → 中性
        #   diff>+0.01 → 维持；-0.01≤diff≤0.01 → 观察
        #   diff<-0.01 且 n≥3 → 降权候选；diff<-0.02 且 n≥5 → 降权提示（入预警）
        def _verdict(diff, n, bench_ok, win=None):
            if bench_ok and n >= 3:
                if diff > 0.01:
                    return "超预期"
                if diff < -0.01:
                    return "低于预期"
                return "持平"
            if n >= 3:
                return "不可比"
            return "数据不足"
        def _action(diff, n, bench_ok, win=None):
            # 只有同期限同口径基准才允许差值裁决；沿用既有判定阈值。
            if bench_ok and n >= 3:
                if diff > 0.01:
                    return "维持"
                if diff < -0.02 and n >= 5:
                    return "降权提示"
                if diff < -0.01:
                    return "降权候选"
                return "观察"
            # 无可比基准时只披露观察统计，不用不同持有期或单独胜率推导降权。
            return "观察"
        _TYPE_LABEL = {"value": "低估值", "revalue": "价值重估", "quality_gap": "质量折价",
                       "pv_consensus": "量价共识", "breakout": "突破", "reversal": "反转",
                       "event": "事件", "tech_sentiment": "短线情绪", "momentum": "动量"}
        # 当前触发状态（机会池内该类型数量——按 otype 计）
        _opp_cnt = defaultdict(int)
        try:
            _oppd = api._read_path(_opp) if _opp else {}
            for _o in _oppd.get("opportunities", []):
                _opp_cnt[_o.get("otype") or "?"] += 1
        except Exception as _source_error:
            api._record_failure('research.live_validation', _source_error)
            pass
        diag = {
            "by_type": [],
            "by_score": [{"band": b, "n": len(v), "avg": round(sum(v) / len(v), 4),
                          "win": round(sum(1 for x in v if x > 0) / len(v), 3)}
                         for b, v in sorted(by_score.items())],
        }
        for ot, v in sorted(by_ot.items()):
            n = len(v)
            avg = sum(v) / n
            win = sum(1 for x in v if x > 0) / n
            b = _benchmark_for(ot, "t1")
            b_avg = b.get("avg_ret")
            bench_ok = b["comparable"]
            diff = (avg - b_avg) if bench_ok else None
            # T+5 是独立期限的观察，不能用于解除或确认 T+1 的裁决。
            _t5v = by_ot_t5.get(ot) or []
            _t5_n = len(_t5v)
            _t5_avg = (sum(_t5v) / _t5_n) if _t5_n else None
            _t5_win = (sum(1 for x in _t5v if x > 0) / _t5_n) if _t5_n else None
            _action0 = _action(diff, n, bench_ok, win)
            _verdict0 = _verdict(diff, n, bench_ok, win)
            _review_tag = "｜T+5 单独统计，不改变 T+1 裁决" if _t5_n else ""
            diag["by_type"].append({
                "otype": ot, "label": _TYPE_LABEL.get(ot, ot), "n": n,
                "avg": round(avg, 4), "win": round(win, 3),
                "bench_avg": round(b_avg, 4) if bench_ok else None,
                "bench_win": b.get("winrate"),
                "diff": round(diff, 4) if diff is not None else None,
                "comparable": b["comparable"], "comparison_status": b["comparison_status"],
                "comparison_note": b["comparison_note"], "horizon_sessions": b["horizon_sessions"],
                "return_basis": actual_basis, "bench_n": b["n"],
                "verdict": _verdict0, "action": _action0,
                "t5_n": _t5_n,
                "t5_avg": round(_t5_avg, 4) if _t5_avg is not None else None,
                "t5_win": round(_t5_win, 3) if _t5_win is not None else None,
                "review_tag": _review_tag,
                "trigger_n": _opp_cnt.get(ot, 0),
            })
        diag["by_type"].sort(key=lambda x: (x["diff"] if x["diff"] is not None else -9))
        # 降权提示必须由同期限同口径差值产生，供既有预警消费者读取。
        _down_types = [t for t in diag["by_type"] if t["action"] == "降权提示"]
        if _down_types:
            diag["down_warn"] = [{
                "label": t["label"], "n": t["n"], "avg": t["avg"],
                "reason": "低于同期限同口径基准",
                "text": f"{t['label']}({t['n']}只 {t['avg']*100:+.2f}%)",
            } for t in _down_types]
    except Exception as _source_error:
        api._record_failure('research.live_validation', _source_error)
        pass
    # ★#80 T+5 批次就绪预告（首批 08-14）
    batches = []
    try:
        by_date = defaultdict(list)
        for e in entries:
            by_date[e.get("entry_date") or ""].append(e)
        for ed, es in sorted(by_date.items()):
            n_t5_done = sum(1 for e in es if (e.get("fwd") or {}).get("t5"))
            # ★2026-08-12 百轮后#118：首批样本明细（让 08-14 复核"从抽象变具体"——
            #   用户看到哪几只即将进入复核、当前 T+1 表现如何）
            _samples = []
            if not batches:   # 只给最早批次附明细
                for e in es:
                    _f = e.get("fwd") or {}
                    _t1 = _f.get("t1") or {}
                    _lt = _f.get("latest") or {}
                    _samples.append({
                        "code": e.get("code"), "name": e.get("name"),
                        "otype": e.get("otype"), "t1": _t1.get("ret"),
                        "latest": _lt.get("ret"),
                    })
            batches.append({"entry_date": ed, "n": len(es), "n_t5_done": n_t5_done,
                            "samples": _samples})
    except Exception as _source_error:
        api._record_failure('research.live_validation', _source_error)
        pass
    t5_due = None
    try:
        # 从最早批次算 T+5 到期日（工作日推算——bars 未覆盖未来交易日，索引法会越界）
        _ed0 = min((b["entry_date"] for b in batches if b["entry_date"]), default=None)
        if _ed0:
            _d0 = _dt.date.fromisoformat(_ed0)
            _cnt, _cur = 0, _d0
            while _cnt < 5:
                _cur += _dt.timedelta(days=1)
                if _cur.weekday() < 5:
                    _cnt += 1
            t5_due = _cur.isoformat()
    except Exception as _source_error:
        api._record_failure('research.live_validation', _source_error)
        pass
    _res = {"ok": True, "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "note": "T+1/T+5 为入池日收盘观察收益；仅同交易日期限、同收益口径基准可计算 diff。月度证据不可比，不据此降权；各期限独立统计。",
            "benchmark_evidence": {"source": _wr.name if _wr else None,
                                   "date": benchmark.get("date"),
                                   "horizons_sessions": benchmark_meta.get("horizons_sessions"),
                                   "horizons_months": benchmark_meta.get("horizons_months"),
                                   "return_basis": benchmark_meta.get("return_basis")},
            "rows": _horizon_rows("t1", "T+1"),
            "rows_t5": _horizon_rows("t5", "T+5"),
            # Shared-ledger net execution replay is a separate contract from old
            # close-to-close observations and opportunity-type win-rate evidence.
            "execution_review": execution_review,
            "batches": batches,
            "t5_first_due": t5_due,
            "t5_first_due_days": max(0, (_dt.date.fromisoformat(t5_due) - _dt.date.today()).days) if t5_due else None,
            "diagnosis": diag,   # ★#88 实盘 T+1 归因（类型/评分段）
            # 保留既有响应字段；不同期限不再相互解除/确认裁决。
            "review": {
                "note": "T+1 与 T+5 分别对照同期限同口径证据；T+5 到期仅更新观察，不自动改变 T+1 裁决。",
                "t5_due": t5_due,
                "down_types": [x["label"] for x in ((diag or {}).get("down_warn") or [])],
                "recovered": [],
                "confirmed": [],
            },
            # ★2026-08-13 #231：批次级复核 + 市场对照（08-14 首批到期的展示层——
            #   pitch_review.py 的批次表/三池/市场基准对照接入 API，pitchtrack 页直接渲染；
            #   复用 risk.pitch_review.review_batch/_pool_stats（异常不阻断，降级空对象））
            "batches_review": api._batch_review_payload(entries),
            # ★2026-08-12 百轮后#115：裁决历史（快照仓聚合——降权/观察/维持演进 + 持续天数，
            #   数据底座 = #114 verdict_snapshot 每日落盘）
            "history": api._verdict_history(),
            }
    api._validation_cache.update({"ver": _pool_ver, "ts": time.time(), "data": _res})
    return _res


def _batch_review_payload(api, entries: list) -> dict:
    """★2026-08-13 #231：批次复核 + 市场对照（pitch_review 逻辑轻量版，供 /api/live/validation 展示）
    按入池批次聚合：T+1 平均/胜率 + 全市场 T+1 中位对照（选股超额）+ T+5 进度 + 三池分布。
    08-14 首批到期后 t5 自动填充——页面无需改版即可呈现批次质量（alpha vs beta 解读）。"""
    out = {"batches": [], "pool_stats": {}, "note": ""}
    try:
        from collections import defaultdict, Counter
        import sqlite3 as _sq4
        import statistics as _st4
        groups = defaultdict(list)
        for e in entries:
            d = str(e.get("entry_date") or "")[:10]
            if d:
                groups[d].append(e)
        def _mkt_median(d0: str, d1: str):
            """全市场 入池日→次交易日 收益中位数（★#308：两子查询+dict 对齐替代 JOIN 全表扫 + 模块缓存）"""
            _key = (d0, d1)
            if _key in api._mkt_median_cache:
                return api._mkt_median_cache[_key]
            try:
                _c4 = _sq4.connect(f"file:{api.CACHE_DIR / 'bars.db'}?mode=ro",
                                   uri=True, timeout=3)
                _a = dict(_c4.execute(
                    "SELECT code, close FROM daily_bar WHERE date=? AND adjust='qfq'", (d0,)).fetchall())
                _b = dict(_c4.execute(
                    "SELECT code, close FROM daily_bar WHERE date=? AND adjust='qfq'", (d1,)).fetchall())
                _c4.close()
                _v = sorted((_b[c] / _a[c] - 1) for c in _a.keys() & _b.keys() if _a[c])
                _res = round(_st4.median(_v), 4) if _v else None
            except Exception as _source_error:
                api._record_failure('research._batch_review_payload', _source_error)
                _res = None
            api._mkt_median_cache[_key] = _res
            # 落盘（历史 (d0,d1) 收益中位数永久确定，追加复用；异常不阻断）
            try:
                api._MKT_CACHE_FILE.write_text(json.dumps({f"{k[0]}|{k[1]}": v for k, v in api._mkt_median_cache.items()},
                                                      ensure_ascii=False), encoding="utf-8")
            except Exception as _source_error:
                api._record_failure('research._batch_review_payload', _source_error)
                pass
            return _res
        for d0 in sorted(groups):
            ents = groups[d0]
            t1s = [(e.get("fwd") or {}).get("t1") for e in ents if (e.get("fwd") or {}).get("t1")]
            t5s = [(e.get("fwd") or {}).get("t5") for e in ents if (e.get("fwd") or {}).get("t5")]
            r1 = [v["ret"] for v in t1s] if t1s else []
            r5 = [v["ret"] for v in t5s] if t5s else []
            _d1 = t1s[0].get("date") if t1s else None
            _mkt = _mkt_median(d0, _d1) if _d1 and _d1 > d0 else None
            out["batches"].append({
                "batch": d0, "n": len(ents),
                "t1_avg": round(sum(r1) / len(r1), 4) if r1 else None,
                "t1_win": round(sum(1 for r in r1 if r > 0) / len(r1), 4) if r1 else None,
                "t5_avg": round(sum(r5) / len(r5), 4) if r5 else None,
                "t5_win": round(sum(1 for r in r5 if r > 0) / len(r5), 4) if r5 else None,
                "n_t5_done": len(r5),
                "mkt_t1_median": _mkt,
                "excess": round(round(sum(r1) / len(r1), 4) - _mkt, 4) if r1 and _mkt is not None else None,
                # ★2026-08-13 #264：类型构成（otype Counter）——批次双维度解读（类型归因 × 入池时点市场环境）
                "types": dict(Counter(str(e.get("otype") or "?") for e in ents)),
            })
        # 三池分布
        _pc = {"auto_pitch": "🅰", "machine_top01": "🅱", "human_select": "🅲"}
        pgrp = defaultdict(list)
        for e in entries:
            _pt = e.get("pool_type") or "unmarked"
            pgrp[_pt].append(e)
        for pt, pes in pgrp.items():
            t5s = [(e.get("fwd") or {}).get("t5") for e in pes if (e.get("fwd") or {}).get("t5")]
            r5 = [v["ret"] for v in t5s] if t5s else []
            out["pool_stats"][pt] = {
                "name": _pc.get(pt, "🅾" if pt == "unmarked" else pt),
                "n": len(pes), "n_t5_done": len(r5),
                "t5_avg": round(sum(r5) / len(r5), 4) if r5 else None,
                "t5_win": round(sum(1 for r in r5 if r > 0) / len(r5), 4) if r5 else None,
            }
        out["note"] = "选股超额 = 批次 T+1 平均 − 全市场中位（正=选股优于市场）；08-14 首批 T+5 到期自动填充"
    except Exception as e:
        api._record_failure('research._batch_review_payload', e)
        out["note"] = f"批次复核暂不可用（{str(e)[:60]}）"
    return out


def _verdict_history(api, days: int = 60) -> dict:
    """读裁决快照仓 → 类型演进时间线 + 降权持续天数（同日期多份去重取最新）"""
    import glob as _g
    import os as _os
    _snaps = []
    for _f in sorted(_g.glob(str(api.BASE / "logs" / "verdict_snapshot_*_*.json")))[-days * 6:]:
        try:
            _snaps.append(api._read_path(Path(_f)))
        except Exception as _source_error:
            api._record_failure('research._verdict_history', _source_error)
            continue
    if not _snaps:
        return {"n": 0, "timeline": {}, "down_days": {}}
    _by_d = {}
    for _s in _snaps:
        _by_d[_s.get("date", "")] = _s
    _snaps = [_by_d[d] for d in sorted(_by_d)]
    _timeline = {}
    for _s in _snaps:
        _d = _s.get("date", "")
        for _t in _s.get("by_type") or []:
            _ot = _t.get("otype") or "?"
            _timeline.setdefault(_ot, []).append({"d": _d[5:], "a": _t.get("action"), "n": _t.get("n")})
    _down_days = {}
    for _ot, _seq in _timeline.items():
        _n = 0
        for _x in reversed(_seq):
            if _x["a"] in ("降权提示", "降权候选"):
                _n += 1
            else:
                break
        if _n:
            _down_days[_ot] = _n
    return {"n": len(_snaps), "first": _snaps[0].get("date", ""), "last": _snaps[-1].get("date", ""),
            "timeline": _timeline, "down_days": _down_days}


def live_review(api) -> dict:
    """★2026-08-11 百轮#37 审批复盘：历史审批 buy 记录 × 远期池实际收益交叉
    回答"审批过的买入实际表现如何"（t1/t5/t20 + 环境留痕），决策质量闭环"""
    import glob as _g
    import os as _os
    _dcur = None
    _dfs = sorted(_g.glob(str(api.BASE / "logs" / "deck_decisions_*.json")), key=_os.path.getmtime)
    if _dfs:
        try:
            _dcur = api._read_path(Path(_dfs[-1]))
        except Exception as _source_error:
            api._record_failure('research.live_review', _source_error)
            _dcur = None
    buys = []
    if isinstance(_dcur, list):
        seen = set()
        for x in _dcur:
            if x.get("action") != "buy":
                continue
            k = (x.get("code"), x.get("date"))
            if k in seen:
                continue
            seen.add(k)
            buys.append(x)
    # 远期池 fwd（最新）
    pool_map = {}
    _pfs = sorted(_g.glob(str(api.BASE / "logs" / "pitch_track_pool_*.json")), key=_os.path.getmtime)
    if _pfs:
        try:
            _pool = api._read_path(Path(_pfs[-1]))
            for e in _pool.get("entries", []):
                pool_map[e.get("code")] = e
        except Exception as _source_error:
            api._record_failure('research.live_review', _source_error)
            pass
    rows = []
    # ★2026-08-12 百轮#104：类型当前状态映射（该审批股类型现在是否降权——复盘时知道
    #   "这笔 revalue 买入的类型现处降权提示"——实盘裁决体系延伸到历史视图）
    #   注：远期池 entry 只有 otype（英文），by_type 以 otype 为键
    _ts_map = {}
    try:
        for _t in ((api.live_validation().get("diagnosis") or {}).get("by_type") or []):
            _ts_map[_t.get("otype")] = {"label": _t.get("label"), "action": _t.get("action")}
    except Exception as _source_error:
        api._record_failure('research.live_review', _source_error)
        pass
    for b in buys:
        code = b.get("code", "")
        pe = pool_map.get(code, {})
        fw = pe.get("fwd", {}) or {}
        _ot = pe.get("otype") or ""
        _ts = _ts_map.get(_ot)
        row = {
            "code": code, "name": pe.get("name", code),
            "decide_date": b.get("date"), "env_level": b.get("env_level") or "—",
            "env_score": b.get("env_score"),
            "entry_date": pe.get("entry_date"),
            "otype": _ot,
            "otype_name": (_ts or {}).get("label", _ot),
            "type_status": _ts["action"] if _ts else None,
            "t1": (fw.get("t1") or {}).get("ret"),
            "t5": (fw.get("t5") or {}).get("ret"),
            "t20": (fw.get("t20") or {}).get("ret"),
            "latest": (fw.get("latest") or {}).get("ret"),
            "in_pool": bool(pe),
        }
        rows.append(row)
    # ★2026-08-11 百轮#60：审批质量分层统计——按环境档位（适合/谨慎/不适合/历史未记）× T+1 表现
    #   样本积累后回答"我在什么环境下审批的质量最高"（env_level 08-11 起留痕，历史审批归"未记"）
    env_groups = {}
    for r in rows:
        if r.get("t1") is None:
            continue
        env = r.get("env_level") or "历史未记"
        g = env_groups.setdefault(env, {"n": 0, "win": 0, "sum_ret": 0.0})
        g["n"] += 1
        if r["t1"] > 0:
            g["win"] += 1
        g["sum_ret"] += r["t1"]
    env_summary = []
    for env, g in sorted(env_groups.items()):
        env_summary.append({"env": env, "n": g["n"],
                            "winrate": round(g["win"] / g["n"], 3),
                            "avg_ret": round(g["sum_ret"] / g["n"], 4)})
    return {"ok": True, "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "n_approved": len(rows), "rows": rows,
            "env_summary": env_summary}


def live_factor_perf(api) -> dict:
    """★2026-08-13 用户需求#272/#273：因子归因业绩（unified.db factor_agg + factor_pitch）
    因子推荐质量：每个因子参与过多少 pitch + 这些 pitch 的 T+1/T+5 实际业绩。
    数据源 unified.db（dev_auto 8.67/8.68 每日重建）。"""
    import time as _t
    _c = getattr(api.live_factor_perf, "_cache", None)
    if _c and _t.time() - _c[0] < 300:
        return _c[1]
    out = {"ok": False, "err": "unified.db 未建成"}
    db = api.CACHE_DIR / "unified.db"
    if not db.exists():
        return out
    try:
        import sqlite3 as _sq
        con = _sq.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
        aggs = [{"factor": r[0], "n_pitch": r[1], "n_done_t5": r[2],
                 "t1_avg": r[3], "t5_avg": r[4], "t5_win": r[5], "excess_avg": r[6]}
                for r in con.execute(
                    "SELECT factor, n_pitch, n_done_t5, t1_avg, t5_avg, t5_win, excess_avg "
                    "FROM factor_agg ORDER BY n_pitch DESC, t5_avg DESC NULLS LAST").fetchall()]
        detail = [{"factor": r[0], "code": r[1], "entry_date": r[2], "pool_type": r[3],
                   "t1": r[4], "t5": r[5]}
                  for r in con.execute(
                      "SELECT factor, code, entry_date, pool_type, t1, t5 "
                      "FROM factor_pitch ORDER BY t5 IS NOT NULL DESC, t5 DESC NULLS LAST LIMIT 80").fetchall()]
        con.close()
        out = {"ok": True,
               "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
               "n_factors": len(aggs), "n_rows": len(detail),
               "factors": aggs, "detail": detail}
    except Exception as e:
        api._record_failure('research.live_factor_perf', e)
        out = {"ok": False, "err": str(e)[:120]}
    api.live_factor_perf._cache = (_t.time(), out)
    return out


def live_factor_ranking(api) -> dict:
    import sqlite3 as _sq
    out = {"ok": True, "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "ranking": [], "config": {}}
    try:
        # 1. 读证据权重配置（evidence_weights 表）
        backtest_w, live_w, min_live, boost = 1.0, 0.4, 20.0, 1.2
        try:
            con = _sq.connect(f"file:{api.CACHE_DIR / 'unified.db'}?mode=ro", uri=True, timeout=3)
            for k, v in con.execute("SELECT key, value FROM evidence_weights").fetchall():
                try:
                    if k == "backtest_w": backtest_w = float(v)
                    elif k == "live_w": live_w = float(v)
                    elif k == "min_live_samples": min_live = float(v)
                    elif k == "live_strong_boost": boost = float(v)
                except Exception as _source_error:
                    api._record_failure('research.live_factor_ranking', _source_error)
            # 2. 实战业绩（factor_agg）
            perf = {}
            for r in con.execute("SELECT factor, n_pitch, t1_avg, t5_avg, t5_win FROM factor_agg").fetchall():
                perf[r[0]] = {"n": r[1] or 0, "t1": r[2], "t5": r[3], "t5w": r[4]}
            con.close()
        except Exception as _source_error:
            api._record_failure('research.live_factor_ranking', _source_error)
            perf = {}
        out["config"] = {"backtest_w": backtest_w, "live_w": live_w, "min_live_samples": min_live,
                         "live_strong_boost": boost, "note": "综合排名分=回测排名×(1-实测权重)+实战排名×实测权重；实测权重=live_w×min(1,pitch样本/min_live_samples)"}
        # 3. 回测 ICIR120（factor_health）
        try:
            from factors.risk.factor_risk import load_health
            health = {}
            for r in load_health():
                try:
                    health[str(r.get("factor") or "")] = float(r.get("icir120") or 0)
                except Exception as _source_error:
                    api._record_failure('research.live_factor_ranking', _source_error)
        except Exception as _source_error:
            api._record_failure('research.live_factor_ranking', _source_error)
            health = {}
        # 4. ★别名映射（主系统财务/技术因子名 → 外包因子名，如 pe_pct→bp / sq_nyoy→sue / roe→f_score）
        #    factor_agg 是主系统因子名，factor_health 是外包因子名——需 alias_of 对齐后匹配实战业绩
        try:
            from factors.signal_family import alias_of
        except Exception as _source_error:
            api._record_failure('research.live_factor_ranking', _source_error)
            alias_of = lambda x: x
        perf_ext = {}
        for f, p in perf.items():
            m = alias_of(f)
            d = perf_ext.setdefault(m, {"n": 0, "t1s": [], "t5s": [], "t5ws": [], "src": []})
            d["n"] += p.get("n", 0)
            if p.get("t1") is not None: d["t1s"].append(p["t1"])
            if p.get("t5") is not None: d["t5s"].append(p["t5"])
            if p.get("t5w") is not None: d["t5ws"].append(p["t5w"])
            d["src"].append(f)
        import statistics as _st
        for m, d in perf_ext.items():
            d["t1"] = _st.mean(d["t1s"]) if d["t1s"] else None
            d["t5"] = _st.mean(d["t5s"]) if d["t5s"] else None
            d["t5w"] = _st.mean(d["t5ws"]) if d["t5ws"] else None
        # 5. 构建因子行（以 factor_health 为主，perf_ext 按外包名关联实战业绩）
        rows = []
        for f, icir in health.items():
            p = perf_ext.get(f) or {}
            n = p.get("n", 0)
            live_metric = p.get("t5") if p.get("t5") is not None else p.get("t1")  # 优先 T+5，未到期用 T+1
            rows.append({"factor": f, "icir120": icir, "n_pitch": n, "live_metric": live_metric,
                         "t1_avg": p.get("t1"), "t5_avg": p.get("t5"), "t5_win": p.get("t5w"),
                         "src_factors": p.get("src", []),
                         "bt_rank": None, "live_rank": None, "composite": None, "live_eff": 0.0})
        # 回测排名（icir120 降序 → 排名 1=最强）
        rows.sort(key=lambda x: -x["icir120"])
        for i, r in enumerate(rows): r["bt_rank"] = i + 1
        # 实战排名（live_metric 降序，仅有 pitch 样本的因子）
        live_rows = [r for r in rows if r["n_pitch"] > 0]
        live_rows.sort(key=lambda x: -(x["live_metric"] if x["live_metric"] is not None else -9))
        for i, r in enumerate(live_rows): r["live_rank"] = i + 1
        # 综合排名分
        for r in rows:
            r["live_eff"] = round(live_w * min(1.0, r["n_pitch"] / max(1.0, min_live)), 3)
            bt_rank = r["bt_rank"]
            lv_rank = r["live_rank"]
            if lv_rank is None:
                r["composite"] = float(bt_rank)   # 无实战样本 → 纯回测
            else:
                r["composite"] = round(bt_rank * (1 - r["live_eff"]) + lv_rank * r["live_eff"], 2)
        # 最终排名（composite 升序）
        rows.sort(key=lambda x: x["composite"])
        for i, r in enumerate(rows): r["rank"] = i + 1
        out["ranking"] = rows
    except Exception as e:
        api._record_failure('research.live_factor_ranking', e)
        out["ok"] = False
        out["err"] = str(e)[:120]
    return out


def _clean_nan(api, o):
    """★2026-08-13 #326：递归清洗 NaN/Infinity → None。
    factor_corr 矩阵含 676 个 NaN，Python json.dumps 默认输出非法字面量 `NaN`，
    前端浏览器 JSON.parse 会抛 SyntaxError → 整个 factor_ui_pack（含生命周期）加载失败。
    必须清洗成 null，前端才能解析。"""
    import math
    if isinstance(o, float):
        return None if (math.isnan(o) or math.isinf(o)) else o
    if isinstance(o, dict):
        return {k: api._clean_nan(v) for k, v in o.items()}
    if isinstance(o, list):
        return [api._clean_nan(v) for v in o]
    return o


def live_factor_ui_pack(api) -> dict:
    out = {"ok": True, "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "usage": {}, "lifecycle": {}, "corr": {}, "frc_rules": {}, "freshness": {},
           "style_rotation": {}, "alert_rules": {}}
    def _latest(prefix):
        try:
            fs = sorted(api._UI_DATA_DIR.glob(f"{prefix}_*.json"), key=lambda p: p.stat().st_mtime)
            return fs[-1] if fs else None
        except Exception as _source_error:
            api._record_failure('research.live_factor_ui_pack', _source_error)
            return None
    for key, prefix in (("usage", "factor_usage"), ("lifecycle", "factor_lifecycle"),
                        ("corr", "factor_corr"), ("frc_rules", "frc_mine_rules"),
                        ("freshness", "factor_data_freshness"),
                        ("style_rotation", "factor_style_rotation"),
                        ("alert_rules", "factor_alert_rules")):
        f = _latest(prefix)
        if f:
            try:
                out[key] = api._clean_nan(api._read_path(f))
            except Exception as _source_error:
                api._record_failure('research.live_factor_ui_pack', _source_error)
                pass
    # ★2026-08-15 数据即时性修复：factor_data_freshness 是因子池清晨快照（反映前一收盘），
    #   傍晚链更新后该文件不重建 → 因子页"健康/清单日期"滞后 1 天。
    #   用实际最新文件覆写 updated/manifest/health_csv 日期（显示真实消费口径，消除观感滞后）。
    try:
        import csv as _csv
        _SD = Path("data/factorpool/output")
        fr = out.get("freshness") or {}
        _mf = sorted(_SD.glob("factor_manifest_*.json"), key=lambda p: p.stat().st_mtime)
        if _mf:
            _mj = api._read_path(_mf[-1])
            fr["manifest"] = {"coverage": f"{len(_mj.get('factors', []))} 因子",
                              "date": _mj.get("date", "")}
            if _mj.get("date"):
                fr["updated"] = _mj["date"]
        _hf = sorted(_SD.glob("health/health_*.csv"), key=lambda p: p.stat().st_mtime)
        if _hf:
            _rows = list(_csv.DictReader(_hf[-1].read_text(encoding="utf-8").splitlines()))
            _hd = _hf[-1].stem.split("_")[-1] if "_" in _hf[-1].stem else ""
            fr["health_csv"] = {"coverage": f"{len(_rows)} 因子", "date": _hd}
        if fr:
            out["freshness"] = fr
    except Exception as _source_error:
        api._record_failure('research.live_factor_ui_pack', _source_error)
        pass
    return out


def live_strong_hits(api) -> dict:
    """★2026-08-11 百轮#68：强因子直通展示（用户"强因子直通 Deck"完整形态）
    跨家族≥2 的原始直通榜（factor_risk 家族代表 × daily CSV rank≤0.10）：
    分级（极强≥6 家族 / 强 4-5 / 一般 2-3）+ Top20（家族数降序 + min_rank 升序）
    + 机会池内标记。5min 缓存（load_strong_hits 重算约 1-2s）。"""
    import time as _t
    _c = getattr(api.live_strong_hits, "_cache", None)
    if _c and _t.time() - _c[0] < 300:
        return _c[1]
    try:
        if str(api.BASE) not in sys.path:
            sys.path.insert(0, str(api.BASE))
        from factors.opportunities.scan import load_strong_hits
        hits = load_strong_hits()
        import sqlite3 as _sq
        con = _sq.connect(f"file:{api.CACHE_DIR / 'stock_basic.db'}?mode=ro", uri=True)
        meta = {r[0]: (r[1], r[2] or "") for r in con.execute(
            "SELECT code, name, industry FROM stock_basic").fetchall()}
        con.close()
        rows = []
        for c, fs in hits.items():
            fams = sorted({v["family"] for v in fs.values()})
            rows.append({
                "code": c,
                "name": (meta.get(c) or ("", ""))[0],
                "industry": (meta.get(c) or ("", ""))[1],
                "n_family": len(fams),
                "families": fams,
                "factors": list(fs.keys()),
                "min_rank": round(min(v["rank"] for v in fs.values()), 3),
            })
        rows.sort(key=lambda x: (-x["n_family"], x["min_rank"]))
        try:
            d = api._read("opp_pool_*.json")
            in_pool = {o["code"] for o in d.get("opportunities", [])} if d else set()
        except Exception as _source_error:
            api._record_failure('research.live_strong_hits', _source_error)
            in_pool = set()
        for r in rows:
            r["in_pool"] = r["code"] in in_pool
        out = {
            "ok": True,
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "n": len(rows),
            "n_extreme": sum(1 for r in rows if r["n_family"] >= 6),
            "n_strong": sum(1 for r in rows if 4 <= r["n_family"] <= 5),
            "n_common": sum(1 for r in rows if r["n_family"] <= 3),
            "n_in_pool": sum(1 for r in rows if r["in_pool"]),
            "top": rows[:20],
            # ★百轮#86：全量 code→n_family 映射（卡片 💪 徽章用——top 20 覆盖不到全部 Pitch 候选）
            "all": {r["code"]: r["n_family"] for r in rows},
        }
        api.live_strong_hits._cache = (_t.time(), out)
        return out
    except Exception as e:
        api._record_failure('research.live_strong_hits', e)
        return {"ok": False, "error": str(e)[:120]}


def live_factor_dash(api) -> dict:
    """因子池全景单 API 聚合（60s 缓存）：
    manifest（95 因子全量）+ health（83 体检）+ flags（6 反向信号命中数）+
    crowding（拥挤度仪表盘）+ risk（FRC 系数）+ decay（衰减预警）+
    new（新因子培育）+ categories（分类计数）。页面一次 fetch 全渲染。"""
    _now = time.time()
    if api._fd_cache["data"] is not None and _now - api._fd_cache["ts"] < 60:
        return api._fd_cache["data"]
    out = {"ok": True, "schema_version": "1.0", "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    _SD = "data/factorpool/output"
    try:
        # 1) manifest 全因子（mtime 取最新）
        _mf = sorted(glob.glob(_SD + "/factor_manifest_*.json"), key=os.path.getmtime)
        if _mf:
            _mj = api._read_path(Path(_mf[-1]))
            out["manifest"] = {
                "date": _mj.get("date"), "n": len(_mj.get("factors", [])),
                "factors": _mj.get("factors", []),
                "health_date": _mj.get("health_date", ""),
            }
            # ★#338 防漂移：health_date 非当天 → 清单状态基于旧体检，前端提示等待
            _hd = _mj.get("health_date", "")
            out["manifest"]["health_stale"] = (datetime.now().strftime("%Y-%m-%d") not in _hd)
            out["categories"] = {}
            for f in _mj.get("factors", []):
                c = f.get("category", "其他")
                out["categories"][c] = out["categories"].get(c, 0) + 1
        # 2) health 体检（mtime 取最新）
        _hf = sorted(glob.glob(_SD + "/health/health_*.csv"), key=os.path.getmtime)
        if _hf:
            import csv as _csv
            _rows = list(_csv.DictReader(open(_hf[-1], encoding="utf-8")))
            out["health"] = {
                "date": _rows[0].get("test_date") or _rows[0].get("last_date") if _rows else "",
                "n": len(_rows), "rows": _rows,
            }
        # 3) 反向 flag 命中（daily CSV 最新，flag_ 列计数）
        _df = sorted(glob.glob(_SD + "/daily_scores/daily_*.csv"), key=os.path.getmtime)
        if _df:
            import csv as _csv2
            _cols = None
            _cnt = {}
            _tot = 0
            _fcodes = {}
            with open(_df[-1], encoding="utf-8", newline="") as _f:
                _rd = _csv2.DictReader(_f)
                _cols = _rd.fieldnames
                for _r in _rd:
                    _tot += 1
                    for _k, _v in _r.items():
                        if _k.startswith("flag_") and str(_v).strip() in ("1", "true", "True"):
                            _cnt[_k] = _cnt.get(_k, 0) + 1
                            _fcodes.setdefault(_k, []).append(_r.get("code", ""))
            out["flags"] = {"date": "", "total": _tot, "counts": _cnt}
            if _cols and "date" in _cols:
                pass
        # 4) crowding 拥挤度仪表盘
        _cf = sorted(glob.glob(_SD + "/crowding_*.json"), key=os.path.getmtime)
        if _cf:
            _cj = api._read_path(Path(_cf[-1]))
            out["crowding"] = {
                "mkt": _cj.get("crowding_mkt"), "pctile": _cj.get("crowding_pctile_252"),
                "zone": _cj.get("zone"), "n_crowded": _cj.get("n_crowded_stocks"),
                "date": _cj.get("date"),
            }
        # 5) FRC 风控系数
        _rf = sorted(glob.glob(_SD + "/risk/risk_multiplier_*.json"), key=os.path.getmtime)
        if _rf:
            _rj = api._read_path(Path(_rf[-1]))
            out["risk"] = _rj
        # ★2026-08-12 用户需求#177：因子实战归因（factor_attribution 报告 → 因子池页"实战 T+5"列）
        try:
            _af = sorted(glob.glob(str(api.BASE / "output" / "factor_attribution_*.json")),
                         key=os.path.getmtime)
            if _af:
                _ad = api._read_path(Path(_af[-1]))
                _attr_map = {}
                for _r in (_ad.get("factors") or []):
                    _attr_map[_r.get("factor")] = {
                        "n": _r.get("n_pitch", 0),
                        "t5_avg": _r.get("t5_avg"),
                        "t5_win": _r.get("t5_win"),
                        "t1_avg": _r.get("t1_avg"),
                    }
                out["attribution"] = _attr_map
        except Exception as _source_error:
            api._record_failure('research.live_factor_dash', _source_error)
            pass
        api._fd_cache.update({"ts": _now, "data": out})
        return out
    except Exception as e:
        api._record_failure('research.live_factor_dash', e)
        return {"ok": False, "error": str(e)[:120]}
