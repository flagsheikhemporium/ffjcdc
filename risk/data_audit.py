# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""risk/data_audit.py — 数据审计（风控前置闸门 · 长期架构）

定位（主文档 4.5③ 数据不可信则策略不可信）：
  策略/回测的错误若源于数据幻觉（未来函数 / 幸存者偏差 / 价格错误 / ST 标记失效），
  风控层无法兜底 —— 数据审计是第一道防线，与 risk_agent（第二道）级联：

      dev_auto 每日调度 ──> DataAuditor.run() ──> 健康度评分
                                   │ FAIL（strict 模式）
                                   ▼
                            阻断策略/回测执行（写 STOP.md 熔断）

设计原则：
1. ★只读审计：绝不修改任何数据文件（修复走独立脚本）
2. ★SQL 聚合 / 集合运算：禁止在 828 万行上做逐行循环（2026-08-07 事故：361 次 LIKE
   全表扫描导致 2 分钟超时被杀）→ 所有检查项在 SQLite 侧聚合或一次性取集合
3. ★检查项注册制：每项独立方法 + 元数据，新增检查只需加一个方法
4. ★阈值走 audit.yaml（兼容 params.yaml data_audit），涨跌停复用 backtest.yaml
5. ★审计即文档：每次运行输出 report/data_audit_report.{md,json}，可追溯历史健康度

用法：
  python risk/data_audit.py                 # 全量审计 + 报告 + 闸门结论
  python risk/data_audit.py --quick         # 轻量审计（dev_auto 每轮调用，只跑关键项）
  python risk/data_audit.py --json          # 只输出 JSON 供程序消费

检查结论来自当前只读查询；历史事故记录不能作为本次数据已经修复或异常正常的证据。
"""
import argparse
import csv
import json
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from data.config import load_config, load_params, resolve_cache_dir


def _merge(base, override):
    result = dict(base)
    for key, value in override.items():
        if isinstance(result.get(key), dict) and isinstance(value, dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = value
    return result


def _load_config() -> dict:
    """模板提供缺省值；旧 params.data_audit 同名项保持优先。"""
    legacy = load_params().get("data_audit") or {}
    return _merge(load_config("audit"), legacy)


class AuditItem:
    """单项检查结果"""

    def __init__(self, check_id, category, name, status, detail, suggestion="", metrics=None):
        self.id = check_id
        self.category = category
        self.name = name
        self.status = status
        self.detail = detail
        self.suggestion = suggestion
        self.metrics = metrics

    def to_dict(self):
        result = {"id": self.id, "category": self.category, "name": self.name,
                  "status": self.status, "detail": self.detail, "suggestion": self.suggestion}
        if self.metrics is not None:
            result["metrics"] = self.metrics
        return result


class DataAuditor:
    """数据审计器：检查项注册制，全部只读"""

    def __init__(self, config: dict = None):
        self.cfg = _merge(_load_config(), config or {})
        self.th = self.cfg.get("thresholds", {})
        cache_dir = self._resolve_cache_dir()
        self.bars_db = cache_dir / "bars.db"
        self.fin_db = cache_dir / "finance.db"
        self.hist_mv_db = cache_dir / "hist_mv.db"
        self.delisted_csv = cache_dir / "delisted_list.csv"
        self.items: list[AuditItem] = []
        self.freshness = {"ok": False, "reason": "尚未完成行情时效核验"}
        self._start_ts = time.time()

    # ---------------- 基础设施 ----------------
    @staticmethod
    def _resolve_cache_dir() -> Path:
        return resolve_cache_dir()

    def _conn(self, db: Path):
        return sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True, timeout=3)

    def _q(self, cur, sql, args=()):
        """查询失败由 run 记为 FAIL，不能把错误字符串当成计数或覆盖率。"""
        row = cur.execute(sql, args).fetchone()
        return row[0] if row else None

    def _add(self, check_id, category, name, status, detail, suggestion="", metrics=None):
        self.items.append(AuditItem(check_id, category, name, status, detail, suggestion, metrics))

    @staticmethod
    def _norm6(code: str) -> str:
        """统一供应商前缀/后缀形式；不根据代码猜板块或上市状态。"""
        s = str(code).strip().upper()
        digits = [part for part in s.split(".") if part.isdigit()]
        return digits[0].zfill(6) if len(digits) == 1 else ""

    def check_freshness(self):
        from data.pipeline_runtime import data_freshness
        self.freshness = data_freshness(self.bars_db)
        self._add("A6", "时效", "行情数据日及覆盖率",
                  "PASS" if self.freshness["ok"] else "FAIL",
                  self.freshness["reason"],
                  "更新可用行情源后补齐缺口；不能用产物生成时间替代真实行情日期")

    # ---------------- A. 完整性 ----------------
    def check_completeness(self):
        con = self._conn(self.bars_db)
        cur = con.cursor()
        n_total = self._q(cur, "SELECT COUNT(*) FROM daily_bar")
        n_codes = self._q(cur, "SELECT COUNT(DISTINCT code) FROM daily_bar")
        n_meta = self._q(cur, "SELECT COUNT(*) FROM bar_meta")
        self._add("A1", "完整性", "全表规模",
                  "PASS" if n_total >= self.th["min_total_rows"] else "WARN",
                  f"daily_bar {n_total:,} 行 / {n_codes} 个代码 / bar_meta {n_meta} 条；"
                  "总行数不证明逐年覆盖或历史成分完整")

        diff = self._q(cur, """SELECT COUNT(*) FROM bar_meta m WHERE m.rows IS NULL OR m.rows !=
            (SELECT COUNT(*) FROM daily_bar b WHERE b.code=m.code AND b.adjust=m.adjust)""") or 0
        self._add("A2", "完整性", "bar_meta 行数漂移",
                  "WARN" if diff else "PASS",
                  f"{diff} 条 meta.rows 与对应代码/复权口径的实际累计行数不符",
                  "核对并重新生成元数据；漂移条目不能作为覆盖证据")

        coverage = self.cfg["coverage"]
        adjust = coverage["adjust"]
        bounds = cur.execute("SELECT MIN(date),MAX(date) FROM daily_bar WHERE adjust=?", (adjust,)).fetchone()
        requested_start = coverage.get("start_date") or (load_params().get("backtest") or {}).get("start")
        start = str(requested_start or bounds[0] or datetime.now().date())[:10]
        end = str(coverage.get("end_date") or datetime.now().date())[:10]
        start_day, end_day = datetime.strptime(start, "%Y-%m-%d"), datetime.strptime(end, "%Y-%m-%d")
        if start_day > end_day:
            raise ValueError("审计起点晚于终点")

        # A3 一次聚合每个历史代码；只有一行命中不能称为完整历史覆盖。
        delisted_since = str(coverage.get("delisted_since") or start)[:10]
        recent_delisted = {}
        if self.delisted_csv.exists():
            with open(self.delisted_csv, encoding="utf-8-sig") as f:
                for row in csv.DictReader(f):
                    security_type = str(row.get("security_type") or "").strip().upper()
                    if security_type and security_type not in coverage["delisted_security_types"]:
                        continue
                    last = (row.get("终止上市日期") or row.get("delist_date") or "").strip()
                    code = self._norm6(row.get("code") or row.get("公司代码") or "")
                    try:
                        datetime.strptime(last, "%Y-%m-%d")
                    except ValueError:
                        continue
                    if code and delisted_since <= last <= end:
                        recent_delisted[code] = last
        histories = {}
        for code, first, last, rows in cur.execute(
                "SELECT code,MIN(date),MAX(date),COUNT(*) FROM daily_bar WHERE adjust=? GROUP BY code", (adjust,)):
            normalized = self._norm6(code)
            if normalized:
                histories[normalized] = (first, last, rows)
        matched, insufficient = set(), set()
        for code, last in recent_delisted.items():
            history = histories.get(code)
            if not history:
                continue
            first, cached_last, rows = history
            # 缓存只在退市之后出现、历史太短或距离退市太远，均不能作为覆盖通过证据。
            gap = (datetime.strptime(last, "%Y-%m-%d") -
                   datetime.strptime(cached_last, "%Y-%m-%d")).days
            if first < last and rows >= self.th["delisted_min_rows"] and 0 <= gap <= self.th["delisted_max_end_gap_days"]:
                matched.add(code)
            else:
                insufficient.add(code)
        missing = set(recent_delisted) - set(histories)
        cov = len(matched) / len(recent_delisted) * 100 if recent_delisted else None
        status = "PASS" if cov is not None and cov >= self.th["delisted_coverage_min"] else "WARN"
        detail = (f"{delisted_since} 起名单样本 {len(recent_delisted)} 只，符合最小历史条件 {cov:.1f}%"
                  f"（缺 {len(missing)} 只 / 历史不足 {len(insufficient)} 只；"
                  f"样本: {sorted(missing | insufficient)[:self.cfg['sample_rows']]}）；"
                  "仅核验所提供名单的最小历史条件，不证明名单完整或逐日历史完整" if cov is not None else
                  "退市名单缺失或没有可核验样本，无法确认退市覆盖及幸存者偏差")
        self._add("A3", "完整性", "退市股覆盖（幸存者偏差）", status,
                  detail,
                  "提供独立且完整的退市名单，逐只核对历史覆盖后重跑回测验收",
                  {"sample_codes": len(recent_delisted), "missing_codes": len(missing),
                   "insufficient_codes": len(insufficient), "minimum_history_coverage_pct": cov,
                   "full_history_verified": False})

        few = cur.execute("SELECT COUNT(*) FROM (SELECT code FROM daily_bar WHERE adjust=? "
                          "GROUP BY code HAVING COUNT(*)<?)",
                          (adjust, self.th["min_rows_per_stock"])).fetchone()[0]
        self._add("A4", "完整性", "短数据股票",
                  "WARN" if few > self.th["short_series_warn_max"] else "PASS",
                  f"{adjust} 行数 <{self.th['min_rows_per_stock']} 的代码 {few} 个；"
                  "缺上市/退市事件资料时不能推断短历史原因")

        grouped = {int(row[0]): row[1:] for row in cur.execute("""SELECT substr(date,1,4),COUNT(*),
            COUNT(DISTINCT code),COUNT(DISTINCT date),MIN(date),MAX(date),
            SUM(turn IS NOT NULL),SUM(is_st IN (0,1)) FROM daily_bar
            WHERE adjust=? AND date BETWEEN ? AND ? GROUP BY substr(date,1,4)""", (adjust, start, end))}
        turnover_start = load_config("backtest", strict=True)["acceptance"]["turnover_start"]
        years = []
        reference = coverage.get("minimum_codes_by_year") or {}
        for year in range(start_day.year, end_day.year + 1):
            rows, codes, sessions, first, last, turn_known, st_known = grouped.get(year, (0, 0, 0, None, None, 0, 0))
            expected = reference.get(str(year), reference.get(year))
            years.append({"year": year, "rows": rows, "codes": codes, "sessions": sessions,
                          "first_date": first, "last_date": last,
                          "turn_present_pct": turn_known / rows * 100 if rows else None,
                          "st_known_pct": (st_known or 0) / rows * 100 if rows else None,
                          "reference_codes": expected,
                          "reference_count_pct": codes / expected * 100 if expected else None,
                          "turnover_date_eligible": bool(first and first >= turnover_start),
                          "turnover_usable": bool(first and first >= turnover_start and turn_known == rows)})
        summaries = [f"{y['year']}: {y['codes']}代码/{y['sessions']}日期/{y['rows']}行"
                     f"（换手已知{y['turn_present_pct'] or 0:.1f}%/ST已知{y['st_known_pct'] or 0:.1f}%）" for y in years]
        self._add("A5", "完整性", "分年覆盖与回测范围", "WARN",
                  f"{adjust}，核验范围 {start}~{end}；" + "；".join(summaries) +
                  f"；{turnover_start} 前换手类结论无效。"
                  "缺少逐年历史成分及交易日基准，无法确认逐日完整性及幸存者偏差；当年为部分年度。",
                  self.cfg.get("data_start_note") or "回测起止日期必须落在有数据且符合该因子时点要求的范围内",
                  {"adjust": adjust, "start": start, "end": end,
                   "start_source": "configured" if requested_start else "cached",
                   "years": years, "missing_years": [y['year'] for y in years if not y['rows']],
                   "full_history_verified": False})
        con.close()

    # ---------------- B. 一致性 ----------------
    def check_consistency(self):
        con = self._conn(self.bars_db)
        cur = con.cursor()
        dup = self._q(cur, "SELECT COUNT(*) FROM (SELECT code,date,adjust FROM daily_bar GROUP BY 1,2,3 HAVING COUNT(*)>1)")
        self._add("B1", "一致性", "重复行", "FAIL" if dup else "PASS", f"{dup} 组 (code,date,adjust) 重复")

        patterns = self.cfg["consistency"]["index_code_patterns"]
        idx = cur.execute("SELECT DISTINCT code FROM daily_bar WHERE " +
                          " OR ".join("code LIKE ?" for _ in patterns), patterns).fetchall() if patterns else []
        self._add("B2", "一致性", "疑似指数代码",
                  "WARN" if len(idx) > self.th["index_code_warn_max"] else "PASS",
                  f"{len(idx)} 个代码命中配置的指数模式（需用资产主表确认）: "
                  f"{[i[0] for i in idx[:self.cfg['sample_rows']]]}")

        wknd = self._q(cur, "SELECT COUNT(*) FROM daily_bar WHERE strftime('%w', date) IN ('0','6')") or 0
        self._add("B3", "一致性", "周末日期", "FAIL" if wknd else "PASS", f"{wknd} 行落在周末")

        future = self._q(cur, "SELECT COUNT(*) FROM daily_bar WHERE date > ?", (datetime.now().strftime("%Y-%m-%d"),)) or 0
        self._add("B4", "一致性", "未来日期", "FAIL" if future else "PASS", f"{future} 行 date 晚于今天")

        adj = dict(cur.execute("SELECT adjust, COUNT(*) FROM daily_bar GROUP BY adjust").fetchall())
        allowed = self.cfg["consistency"]["allowed_adjustments"]
        self._add("B5", "一致性", "adjust 分布", "WARN" if set(adj) - set(allowed) or not adj else "PASS",
                  "; ".join(f"{k}={v:,}" for k, v in adj.items()) or "没有可核验记录")
        invalid_dates = self._q(cur, """SELECT COUNT(*) FROM daily_bar
            WHERE length(date)!=10 OR date(date,'+0 day') IS NULL OR date(date,'+0 day')!=date""")
        self._add("B6", "一致性", "非法日期", "FAIL" if invalid_dates else "PASS",
                  f"{invalid_dates} 行不是有效的 YYYY-MM-DD 日期")
        con.close()

    # ---------------- C. 价格合理性 ----------------
    def check_price(self):
        con = self._conn(self.bars_db)
        cur = con.cursor()
        from data.bar_quality import SUSPENSION_SQL, INVALID_OHLC_SQL
        suspended = self._q(cur, f"SELECT COUNT(*) FROM daily_bar WHERE {SUSPENSION_SQL}") or 0
        bad = self._q(cur, f"SELECT COUNT(*) FROM daily_bar WHERE {INVALID_OHLC_SQL} "
                           f"AND NOT COALESCE({SUSPENSION_SQL},0)") or 0
        _c1_max = self.th["c1_ohlc_warn_max"]
        _status = "FAIL" if bad > _c1_max else ("WARN" if bad else "PASS")
        self._add("C1", "价格", "OHLC 关系/正数", _status,
                  f"{bad} 行异常报价（阈值 {_c1_max} 行内为 WARN）；"
                  f"另 {suspended} 行确认为停牌占位，不可成交；原始报价保持不变")

        dev = self._q(cur, """SELECT COUNT(*) FROM daily_bar WHERE preclose>0 AND pct_chg IS NOT NULL
            AND abs(pct_chg - (close/preclose-1)*100) > ?""", (self.th["max_pct_deviation"],)) or 0
        self._add("C2", "价格", "pct_chg 一致性", "WARN" if dev else "PASS",
                  f"{dev} 行 pct_chg 与 close/preclose 偏差 >{self.th['max_pct_deviation']}pp")

        neg = self._q(cur, "SELECT COUNT(*) FROM daily_bar WHERE volume<0 OR amount<0 OR turn<0") or 0
        self._add("C3", "价格", "负量额", "FAIL" if neg else "PASS", f"{neg} 行 volume/amount/turn 为负")

        self._check_price_limits(con)

        n_total2 = self._q(cur, "SELECT COUNT(*) FROM daily_bar")
        unclassified = self._q(cur, f"""SELECT COUNT(*) FROM daily_bar WHERE
            (volume IS NULL OR amount IS NULL OR volume=0 OR amount=0 OR pct_chg IS NULL)
            AND NOT COALESCE({SUSPENSION_SQL},0)""")
        suspension_ratio = suspended / n_total2 if n_total2 else 0
        self._add("C6", "价格", "停牌与未知交易状态",
                  "WARN" if (not n_total2 or suspension_ratio >= self.th["suspension_ratio_warn"] or
                             unclassified > self.th["unclassified_state_warn_max"]) else "PASS",
                  f"{suspended} 行确认为停牌占位（{suspension_ratio*100:.2f}%）；"
                  f"另 {unclassified} 行零量/零额/缺量额/缺涨跌幅且不满足停牌互证，交易状态未知。"
                  "未知记录不能被归为正常停牌或可成交报价",
                  metrics={"confirmed_suspension_rows": suspended, "unknown_state_rows": unclassified,
                           "total_rows": n_total2})

        st, known, unknown, invalid = cur.execute("""SELECT COALESCE(SUM(is_st=1),0),
            COALESCE(SUM(is_st IN (0,1)),0),COALESCE(SUM(is_st IS NULL),0),
            COALESCE(SUM(is_st IS NOT NULL AND is_st NOT IN (0,1)),0) FROM daily_bar""").fetchone()
        st_ratio = st / known if known else 0
        unknown_pct = unknown / n_total2 * 100 if n_total2 else 0
        status = ("FAIL" if invalid or unknown_pct > self.th["st_unknown_pct_max"] else
                  "WARN" if not known or st_ratio < self.th["st_ratio_min"] else "PASS")
        self._add("C5", "价格", "ST 标记有效性", status,
                  f"已知ST {st} 行 / 已知非ST {known-st} 行 / NULL未知 {unknown} 行"
                  f"（{unknown_pct:.2f}%）/ 非法标记 {invalid} 行；"
                  f"已知样本中ST占比 {st_ratio*100:.4f}%。"
                  "比例低只提示独立核验，不能据此将NULL视为非ST，也不能证明某行标签错误；"
                  "比例通过不证明逐日历史标签正确",
                  "缺失历史ST保持为空并阻止升级为完整验收；用独立历史状态源核验",
                  {"st_rows": st, "non_st_rows": known-st, "unknown_rows": unknown,
                   "invalid_rows": invalid, "unknown_pct": unknown_pct})
        con.close()

    def _check_price_limits(self, con):
        """分批检查候选，复用执行引擎同一历史规则；不逐代码重扫全表。"""
        import numpy as np
        from backtest.core import _limit_rates

        cfg = load_config("backtest", strict=True)
        limits = cfg["price_limits"]
        rates = [float(limits["default"]), float(limits["st"])] + [float(r["rate"]) for r in limits.get("rules", [])]
        tolerance = float(cfg["execution"]["limit_tolerance"]) * 100
        if not all(np.isfinite(rate) and rate > 0 for rate in rates) or not np.isfinite(tolerance) or tolerance < 0:
            raise ValueError("涨跌停规则或容差无效，无法核验")
        # 候选最小阈值来自配置，不能用全市场统一上限排除真实异常。
        candidates = con.execute("""SELECT code,date,pct_chg,is_st,adjust FROM daily_bar
            WHERE pct_chg IS NOT NULL AND abs(pct_chg)>? ORDER BY date""", (min(rates) * 100 + tolerance,))
        over_count, uncertain_count, over_codes = 0, 0, set()
        sample, uncertain_sample = [], []
        sample_rows = int(self.cfg["sample_rows"])
        while True:
            chunk = candidates.fetchmany(10000)
            if not chunk:
                break
            by_day = {}
            for row in chunk:
                by_day.setdefault(row[1], []).append(row)
            for day, rows in by_day.items():
                codes = [self._norm6(r[0]) or r[0] for r in rows]
                states = np.array([r[3] if r[3] in (0, 1) else np.nan for r in rows], dtype=float)
                # 未知ST不能被断言成ST：先用非ST上限识别确定超过两种可能上限的行，
                # 再把只超过保守ST上限的行单列为待核验。
                known_rates = _limit_rates(codes, day, np.nan_to_num(states), limits) * 100
                conservative_rates = _limit_rates(codes, day, states, limits) * 100
                for row, normal_rate, conservative_rate in zip(rows, known_rates, conservative_rates):
                    code, date, pct, state, adjust = row
                    evidence = {"code": code, "date": date, "pct_chg": pct,
                                "limit_pct": float(normal_rate), "adjust": adjust}
                    if abs(pct) > normal_rate + tolerance:
                        over_count += 1
                        over_codes.add(code)
                        sample.append(evidence)
                    elif state not in (0, 1) and abs(pct) > conservative_rate + tolerance:
                        uncertain_count += 1
                        uncertain_sample.append(evidence)
                sample = sorted(sample, key=lambda row: abs(row["pct_chg"]), reverse=True)[:sample_rows]
                uncertain_sample = sorted(uncertain_sample, key=lambda row: abs(row["pct_chg"]), reverse=True)[:sample_rows]
        text = [f"{r['code']}@{r['date']}:{r['pct_chg']:.2f}%（规则{r['limit_pct']:.0f}%）" for r in sample]
        self._add("C4", "价格", "涨跌幅超限", "WARN" if over_count or uncertain_count else "PASS",
                  f"按backtest历史板块/ST规则、容差{tolerance:g}pp，超出已配置上限 {over_count} 行/{len(over_codes)}代码；"
                  f"ST未知且仅超过保守ST上限 {uncertain_count} 行；样本: {text}。"
                  "缺上市/复牌事件日历，超限行须逐项核验，不能自动豁免为正常；不按低昨收或历史长度静默排除",
                  metrics={"over_limit_rows": over_count, "over_limit_codes": len(over_codes),
                           "unknown_st_boundary_rows": uncertain_count, "samples": sample,
                           "unknown_st_samples": uncertain_sample, "tolerance_pp": tolerance})

    # ---------------- D. 量价一致性 ----------------
    def check_volume(self):
        import pandas as pd
        from data.cache import normalize_units
        con = self._conn(self.bars_db)
        cur = con.cursor()
        lo, hi = self.th["amount_ratio_range"]
        trim_lo, trim_hi = self.th["amount_ratio_trim_range"]
        since = (datetime.now() - timedelta(days=self.cfg["amount_check"]["lookback_calendar_days"])).date().isoformat()
        groups = []
        declared = load_config("daily_sources").get("sources", {})
        for source, adjust in cur.execute(
                "SELECT DISTINCT source,adjust FROM daily_bar WHERE date>=?", (since,)).fetchall():
            if adjust not in self.cfg["amount_check"]["adjust_priority"]:
                continue
            # 与消费端共用单位换算，不能直接拿千元/手和元/股混合求均值。
            unit = normalize_units(pd.DataFrame([{"source": source, "amount": 1.0, "volume": 1.0}])).iloc[0]
            factor = float(unit.amount / unit.volume)
            eligible, retained, mean = cur.execute("""SELECT COUNT(*),
                COALESCE(SUM(r BETWEEN ? AND ?),0),AVG(CASE WHEN r BETWEEN ? AND ? THEN r END)
                FROM (SELECT ?*amount/(volume*close) r FROM daily_bar
                      WHERE amount>0 AND volume>0 AND close>0 AND source=? AND adjust=? AND date>=?)""",
                (trim_lo, trim_hi, trim_lo, trim_hi, factor, source, adjust, since)).fetchone()
            if eligible:
                excluded = (eligible-retained) / eligible * 100
                units_known = source in declared or source == "tushare_backup"
                group_ok = mean is not None and lo <= mean <= hi and excluded <= self.th["amount_ratio_outlier_pct_max"]
                groups.append({"source": source, "adjust": adjust, "eligible_rows": eligible,
                               "retained_rows": retained, "excluded_pct": excluded, "trimmed_mean": mean,
                               "unit_ratio_multiplier": factor, "units_declared": units_known,
                               "price_basis_verified": adjust == "none",
                               "status": "PASS" if group_ok and units_known and adjust == "none" else "WARN"})
        selected_adjust = next((a for a in self.cfg["amount_check"]["adjust_priority"]
                                if any(g["adjust"] == a for g in groups)), None)
        selected = [g for g in groups if g["adjust"] == selected_adjust]
        eligible = sum(g["eligible_rows"] for g in selected)
        retained = sum(g["retained_rows"] for g in selected)
        med = sum(g["trimmed_mean"] * g["retained_rows"] for g in selected
                  if g["trimmed_mean"] is not None) / retained if retained else None
        excluded_pct = (eligible - retained) / eligible * 100 if eligible else None
        status = "PASS" if groups and all(g["status"] == "PASS" for g in groups) else "WARN"
        self._add("D1", "量价", "amount 单位校验", status,
                  (f"{since}起/{selected_adjust}量价比筛选后均值 {float(med):.3f}（配置区间{lo}~{hi}）；"
                   if med is not None else f"{since}起量价比无法计算；") +
                  f"可计算样本{eligible}行，区间[{trim_lo},{trim_hi}]外{eligible-retained}行。"
                  "按来源共用normalize_units换算，逐来源/复权口径结果见metrics.groups。"
                  "筛选不能隐去单位异常；前复权量价基准不能直接独立验证，保留WARN",
                  metrics={"adjust": selected_adjust, "eligible_rows": eligible, "retained_rows": retained,
                           "excluded_pct": excluded_pct, "trimmed_mean": med, "groups": groups})
        con.close()

    # ---------------- E. 财报审计 ----------------
    def check_finance(self):
        if not self.fin_db.exists():
            self._add("E1", "财报", "财报库存在", "WARN", "finance.db 不存在")
            return
        con = self._conn(self.fin_db)
        cur = con.cursor()
        today = datetime.now().strftime("%Y-%m-%d")
        n = self._q(cur, "SELECT COUNT(*) FROM finance_report") or 0
        codes = self._q(cur, "SELECT COUNT(DISTINCT code) FROM finance_report") or 0
        self._add("E1", "财报", "规模", "PASS" if n else "WARN", f"{n:,} 行 / {codes} 只")

        future = self._q(cur, "SELECT COUNT(*) FROM finance_report WHERE period > ?", (today,)) or 0
        self._add("E2", "财报", "未来报告期", "FAIL" if future else "PASS", f"{future} 行 period 晚于今天")

        nulls = self._q(cur, "SELECT COUNT(*) FROM finance_report WHERE net_profit IS NULL OR revenue IS NULL") or 0
        pct = nulls / n * 100 if n else 0
        self._add("E3", "财报", "核心字段缺失", "WARN" if pct > self.th["finance_null_pct_max"] else "PASS",
                  f"{nulls} 行（{pct:.2f}%）net_profit/revenue 为空")

        sqz = self._q(cur, """SELECT COUNT(*) FROM finance_report
            WHERE (sq_net_profit IS NULL OR sq_net_profit=0) AND net_profit IS NOT NULL AND net_profit!=0""") or 0
        cov = (1 - sqz / n) * 100 if n else 0
        self._add("E4", "财报", "单季自算覆盖率", "WARN" if cov < self.th["sq_calc_coverage_min"] else "PASS",
                  f"自算覆盖率 {cov:.1f}%（{sqz} 行有累计无单季）")

        finance_cfg = self.cfg["finance"]
        period_since = f"{datetime.now().year-finance_cfg['period_lookback_years']}-01-01"
        quarter_ends = finance_cfg["quarter_ends"]
        if not quarter_ends:
            raise ValueError("财报季度末配置为空")
        bad_period = self._q(cur, "SELECT COUNT(*) FROM finance_report WHERE period>=? AND "
                             "substr(period,6,5) NOT IN (" + ",".join("?" for _ in quarter_ends) + ")",
                             (period_since, *quarter_ends))
        self._add("E5", "财报", "报告期格式", "WARN" if bad_period else "PASS",
                  f"{period_since}起 {bad_period} 行不符合配置的季度末")

        columns = {row[1] for row in cur.execute("PRAGMA table_info(finance_report)")}
        if "ann_date" not in columns:
            self._add("E6", "财报", "PIT 披露日", "WARN", "无ann_date字段，无法核验真实披露日；固定延迟只能作为近似",
                      "接入含真实披露日的财报源；禁止将报告期当成信号可知日期")
        else:
            unknown = self._q(cur, "SELECT COUNT(*) FROM finance_report WHERE ann_date IS NULL OR trim(ann_date)=''")
            invalid = self._q(cur, """SELECT COUNT(*) FROM finance_report WHERE ann_date IS NOT NULL
                AND trim(ann_date)!='' AND (length(ann_date)!=10 OR date(ann_date,'+0 day') IS NULL
                OR date(ann_date,'+0 day')!=ann_date OR ann_date<period OR ann_date>?)""", (today,))
            unknown_pct = unknown / n * 100 if n else 0
            self._add("E6", "财报", "PIT 披露日", "FAIL" if invalid else
                      "WARN" if not n or unknown_pct > self.th["finance_ann_unknown_pct_max"] else "PASS",
                      f"ann_date缺失{unknown}行、非法/早于报告期/晚于今天{invalid}行；"
                      "字段存在和格式通过仍不证明历史更正数据在当时已可知")
        con.close()

    # ---------------- F. PIT 状态 ----------------
    def check_pit(self):
        if self.hist_mv_db.exists():
            con = self._conn(self.hist_mv_db)
            cur = con.cursor()
            n = self._q(cur, "SELECT COUNT(*) FROM hist_mv") or 0
            months = self._q(cur, "SELECT COUNT(DISTINCT month) FROM hist_mv") or 0
            con.close()
            status = "WARN" if n == 0 else "PASS"
            self._add("F1", "PIT", "历史市值", status,
                      f"hist_mv {n} 行 / {months} 个月；仅证明库中有记录，未认证逐月股票池完整性或可知时点")
        else:
            self._add("F1", "PIT", "历史市值", "WARN", "hist_mv.db 不存在")

        cache_dir = self.bars_db.parent
        mv = {p.name: p.stat().st_size for p in cache_dir.glob("circ_mv*.csv")}
        self._add("F2", "PIT", "市值映射文件", "PASS" if mv else "WARN", f"{mv}")

    # ---------------- 主流程 ----------------
    def run(self, quick=False):
        self.items = []
        self._start_ts = time.time()
        checks = [self.check_freshness, self.check_completeness, self.check_consistency,
                  self.check_price, self.check_volume]
        if not quick:
            checks += [self.check_finance, self.check_pit]
        if not self.cfg.get("enabled"):
            checks = []
            self._add("CONFIG", "配置", "审计已停用", "FAIL", "未执行审计，不能证明数据可信")
        for check in checks:
            try:
                check()
            except Exception as exc:
                self._add(f"ERROR_{check.__name__}", "核验失败", check.__name__, "FAIL",
                          f"无法完成核验: {type(exc).__name__}: {exc}", "恢复数据源/配置/表结构后重新核验；不得按通过处理")

        n = len(self.items)
        score_map = self.cfg.get("health_scores") or load_config("audit")["health_scores"]
        total = sum(score_map[i.status] for i in self.items)
        health = total / n * 100 if n else 0
        n_pass = sum(1 for i in self.items if i.status == "PASS")
        n_warn = sum(1 for i in self.items if i.status == "WARN")
        n_fail = sum(1 for i in self.items if i.status == "FAIL")
        fails = [i.name for i in self.items if i.status == "FAIL"]

        # 闸门判定
        blocked = False
        reason = ""
        if n_fail and self.cfg["strict"]:
            blocked = True
            reason = f"数据审计 FAIL {n_fail} 项（{fails}）→ 数据不可信，阻断策略/回测执行"
        elif self.cfg.get("warn_block") and n_warn >= self.cfg["warn_block_count"]:
            blocked = True
            reason = f"数据审计 WARN {n_warn} 项 ≥ 阈值 → 阻断"

        result = {
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "elapsed_sec": round(time.time() - self._start_ts, 1),
            "quick": quick,
            "health": round(health, 1),
            "n_items": n,
            "n_pass": n_pass, "n_warn": n_warn, "n_fail": n_fail,
            "fails": fails,
            "blocked": blocked,
            "block_reason": reason,
            "items": [i.to_dict() for i in self.items],
            "freshness": self.freshness,
        }
        return result

    def gate(self):
        """供策略/回测前置调用：False 表示数据不可信，必须阻断"""
        r = self.run(quick=True)
        return not r["blocked"], r

    def save_report(self, result: dict) -> tuple[Path, Path]:
        out_dir = BASE / self.cfg["report_dir"]
        out_dir.mkdir(parents=True, exist_ok=True)
        # ★2026-08-10 写保护修复：固定名多次写被环境锁 → 时间戳文件名（读取方 glob 取最新）
        _ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        md_path = out_dir / f"data_audit_report_{_ts}.md"
        json_path = out_dir / f"data_audit_report_{_ts}.json"
        json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

        lines = [f"# 数据审计报告 · {result['ts']}",
                 "",
                 f"- 健康度: **{result['health']} / 100**（{result['n_items']} 项: "
                 f"PASS {result['n_pass']} / WARN {result['n_warn']} / FAIL {result['n_fail']}）",
                 f"- 耗时: {result['elapsed_sec']}s（quick={result['quick']}）",
                 f"- 闸门: {'🔴 阻断' if result['blocked'] else '🟢 放行'} — {result['block_reason'] or '未触发已配置阻断阈值；不代表完整性已获认证'}",
                 ""]
        cur_cat = None
        for i in result["items"]:
            if i["category"] != cur_cat:
                cur_cat = i["category"]
                lines.append(f"\n## {cur_cat}")
                lines.append("")
            lines.append(f"- [{i['status']}] **{i['name']}**: {i['detail']}")
            if i["suggestion"]:
                lines.append(f"  - 建议: {i['suggestion']}")
        lines.append("\n---\n\n*本报告由 risk/data_audit.py 自动生成，阈值见 config/audit.yaml.example；兼容 params.data_audit；涨跌停规则同 backtest.yaml*")
        md_path.write_text("\n".join(lines), encoding="utf-8")
        return md_path, json_path


def main():
    ap = argparse.ArgumentParser(description="数据审计（风控前置闸门）")
    ap.add_argument("--quick", action="store_true", help="轻量审计（dev_auto 每轮用）")
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    args = ap.parse_args()

    auditor = DataAuditor(_load_config())
    result = auditor.run(quick=args.quick)
    md_path, json_path = auditor.save_report(result)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"数据审计完成: 健康度 {result['health']}/100 "
              f"(PASS {result['n_pass']}/WARN {result['n_warn']}/FAIL {result['n_fail']}) "
              f"[{result['elapsed_sec']}s]")
        for i in result["items"]:
            print(f"  [{i['status']:4}] {i['name']}: {i['detail']}")
        print(f"闸门: {'🔴 阻断 - ' + result['block_reason'] if result['blocked'] else '🟢 放行'}")
        print(f"报告: {md_path}\n      {json_path}")
    sys.exit(1 if result["blocked"] else 0)


if __name__ == "__main__":
    main()
