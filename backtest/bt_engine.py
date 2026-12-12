# free signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""独立研究入口：方向策略使用共享T+1持仓账本。

分类策略按历史三池目标权重调仓，右侧止损收盘触发后于次日开盘执行。
方向回测必须提供开盘价和执行面板；结果包含统一验收证据。
"""
import argparse
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import numpy as np
import pandas as pd
import yaml

from data.cache import DailyCache, CACHE_DIR
from factors.factor_engine import compute_factor_panel, FACTOR_FUNCS
from risk.risk_agent import RiskAgent
from risk.stop_rules import StopRules
from strategy.stock_state import classify_series
from strategy.breakout_confirm import breakout_filter
from backtest.core import COST_PER_SIDE, period_backtest, compute_metrics
from data.config import load_params, load_config

CFG = load_params()
MV_MAP_CSV = str(CACHE_DIR / "circ_mv_map.csv")

# 分类策略参数（params.yaml stock_state/layers 可覆盖）
HARD_STOP = CFG.get("risk", {}).get("stop_loss_pct", 0.07)
HIGH_DD = CFG.get("risk", {}).get("high_drawdown_exit", 0.08)
COST = COST_PER_SIDE


class BtEngine:
    """全链路回测引擎（向量化简化版，聚焦策略逻辑验证）"""

    def __init__(self, topn: int = 10, cash: float = 1_000_000, start: str = "2020-01-01",
                 end: str = "2025-12-31"):
        self.topn = topn
        self.cash = cash
        self.start, self.end = start, end
        self.cache = DailyCache(read_only=True)
        self.risk_agent = RiskAgent(CFG.get("risk", {}))
        self.stop_rules = StopRules(CFG.get("risk", {}))

    def load_panel(self, codes, min_len=None):
        """兼容价格读取；不按未来完整度筛选股票。"""
        return self.load_panel_full(codes, min_len)[1]

    def load_panel_full(self, codes, min_len=None):
        """并集日期面板，上市/停牌缺失保留NaN；准入由每个信号时点判断。"""
        days = load_config("backtest", strict=True)["execution"]["warmup_calendar_days"]
        history_start = (pd.Timestamp(self.start) - pd.Timedelta(days=days)).strftime("%Y-%m-%d")
        batch = self.cache.get_daily_batch(codes, start=history_start, end=self.end, adjust="qfq")
        panel = {code: frame.set_index("date").sort_index() for code, frame in batch.items()}
        if not panel:
            raise ValueError("指定窗口没有本地行情")
        closes = pd.DataFrame({code: frame["close"] for code, frame in panel.items()}).sort_index()
        return panel, closes

    @staticmethod
    def _execution_panels(panel, closes):
        return {field: pd.DataFrame({code: frame[field] for code, frame in panel.items()})
                .reindex(index=closes.index, columns=closes.columns)
                for field in ("open", "high", "low", "volume", "preclose", "is_st")}

    @staticmethod
    def _load_mv_map():
        from backtest.bt_runner import _load_mv
        return _load_mv()

    def backtest_direction(self, closes: pd.DataFrame, direction: dict,
                           cost: float = None, opens=None, highs=None, lows=None, volumes=None, precloses=None, is_st=None) -> dict:
        """方向化因子回测：每月末排名 → Top N 等权（统一 T+1 open + 一字板 + 真实成本）。

        direction: 因子方向表（factors/direction 或自定义）
        cost: 买卖共同的佣金+滑点率，按实际成交金额扣费；卖出另计分段印花税。
        opens: 必需；其余执行面板缺失时通过验收诊断披露。
        """
        if opens is None:
            raise ValueError("方向回测必须提供开盘价；不再支持收盘成交近似")
        minimum = load_config("backtest", strict=True)["execution"]["min_listing_sessions"]
        eligible = closes.notna().cumsum() >= minimum
        # 因子面板（方向化，越大越好）
        panels = {}
        for name, sign in direction.items():
            if sign == 0 or name not in FACTOR_FUNCS:
                continue
            raw = FACTOR_FUNCS[name](closes.astype(float))  # ★向量化：整矩阵一次算
            panels[name] = raw * sign
        if not panels:
            raise ValueError("无有效因子")

        # 综合分（等权合并各因子，先归一化排名）
        score = pd.DataFrame(0.0, index=closes.index, columns=closes.columns)
        for name, p in panels.items():
            score = score + p.where(eligible).rank(axis=1, pct=True)   # 每日期截面排名 0-1
        score = score / len(panels)

        # 统一调仓回测（T+1 open 买入 + 一字板过滤 + 真实换手成本）
        ret = period_backtest(closes, opens, highs, score, self.topn,
                              rebalance="M", cost_per_side=cost, lows=lows, volumes=volumes,
                              precloses=precloses, is_st=is_st, start=self.start)
        execution = ret.attrs.get("execution", {})
        ret = ret.loc[ret.index.astype(str) >= self.start]
        n_months = len(pd.Series(ret.index.astype(str).str[:7]).unique())
        result = self._metrics(ret, execution.get("cost_paid", 0), n_months)
        from backtest.bt_report import evaluate_acceptance
        result.update(execution=execution, acceptance=evaluate_acceptance(ret, execution=execution))
        return result

    def backtest_classified(self, panel, closes, use_mv_pool=True, use_breakout=True,
                            mv_map=None) -> dict:
        """三池评分/仓位与右侧纪律，统一委托共享T+1持仓账本。"""
        cfg = load_config("backtest", strict=True)
        settings = cfg["classified"]
        if use_breakout and self.start < cfg["acceptance"]["turnover_start"]:
            raise ValueError("2019年前换手率缺失，禁止使用换手拥挤过滤")
        p = self._execution_panels(panel, closes)
        valid = closes.gt(0) & p["volume"].gt(0)
        clean = closes.where(valid)
        minimum = int(cfg["execution"]["min_listing_sessions"])
        eligible = valid.cumsum() >= minimum
        scores = {pool: self._build_score(clean, factors, eligible)
                  for pool, factors in settings["factors"].items()}
        states = pd.DataFrame({code: classify_series(clean[code], CFG.get("stock_state", {}))
                               for code in closes.columns})
        breakout = pd.DataFrame(True, index=closes.index, columns=closes.columns)
        if use_breakout:
            bc = settings["breakout"]
            for code, frame in panel.items():
                volume = p["volume"][code].where(valid[code])
                turns = frame["turn"].reindex(closes.index).where(valid[code])
                turns.loc[turns.index.astype(str).str[:10] < cfg["acceptance"]["turnover_start"]] = np.nan
                surge = (volume > float(bc["volume_surge_mult"]) * volume.rolling(int(bc["volume_window"])).mean())
                surge &= volume > volume.rolling(int(bc["short_volume_window"])).mean()
                crowded = turns.rolling(int(bc["turn_window"])).median() > turns.expanding().quantile(float(bc["crowded_turn_quantile"]))
                breakout[code] = surge & ~crowded & turns.notna()
        historical_mv = None
        notes = []
        if use_mv_pool:
            if isinstance(mv_map, pd.DataFrame):
                historical_mv = mv_map.sort_index()
            else:
                historical_mv = self._load_mv_map()
                if mv_map is not None:
                    notes.append("已忽略非时点市值快照，改用历史月度市值")
        ym = closes.index.astype(str).str[:7]
        interval = int(CFG["pools"]["rebalance_interval"])
        if interval < 1:
            raise ValueError("分类调仓月间隔必须为正整数")
        month_ends = pd.Series(closes.index).groupby(ym).max()
        signal_dates = month_ends.iloc[::interval].tolist()
        targets = pd.DataFrame(np.nan, index=closes.index, columns=closes.columns)
        stop_roles = pd.DataFrame(False, index=closes.index, columns=closes.columns)
        for date in signal_dates:
            pos = closes.index.get_loc(date)
            if pos < int(settings["min_signal_sessions"]) or str(date)[:10] < self.start:
                continue
            allowed = eligible.loc[date] & valid.loc[date]
            pools = {pool: states.columns[(states.loc[date] == pool) & allowed].tolist()
                     for pool in settings["pool_caps"]}
            if use_mv_pool:
                past = historical_mv.index[historical_mv.index.astype(str) < str(date)[:7]]
                if not len(past):
                    notes.append("部分分类信号缺少历史市值快照，已跳过")
                    continue
                row = historical_mv.loc[past[-1]].reindex(closes.columns).where(allowed)
                median = row.median()
                # 缺市值的股票不擅自判定大/小盘。
                pools = {pool: [code for code in codes if pd.notna(row.get(code))]
                         for pool, codes in pools.items()}
                small_right = [code for code in pools["right"] if row[code] < median]
                pools["right"] = [code for code in pools["right"] if code not in small_right]
                pools["left"].extend(small_right)
            if use_breakout:
                pools["right"] = [code for code in pools["right"] if bool(breakout.loc[date, code])]
            sizes = {pool: max(len(codes), 1) for pool, codes in pools.items()}
            total = sum(sizes.values())
            weights = {pool: max(size / total, float(settings["min_pool_weight"])) for pool, size in sizes.items()}
            weight_sum = sum(weights.values())
            targets.loc[date] = 0.0
            for pool, codes in pools.items():
                selected = scores[pool].loc[date, codes].dropna().nlargest(int(settings["pool_caps"][pool])).index
                if len(selected):
                    targets.loc[date, selected] = weights[pool] / weight_sum / len(selected)
                    if pool == "right":
                        stop_roles.loc[date, selected] = True
        dummy_score = pd.DataFrame(np.nan, index=closes.index, columns=closes.columns)
        ret = period_backtest(closes, p["open"], p["high"], dummy_score, self.topn,
                              lows=p["low"], volumes=p["volume"], precloses=p["preclose"], is_st=p["is_st"],
                              start=self.start, target_weights=targets, stop_eligible=stop_roles,
                              stop_rules={"hard_stop": CFG["risk"]["stop_loss_pct"],
                                          "high_drawdown": CFG["risk"]["high_drawdown_exit"]},
                              signal_dates=signal_dates)
        evidence = ret.attrs["execution"]
        evidence["warnings"] = sorted(set(evidence["warnings"] + notes))
        ret = ret.loc[ret.index.astype(str) >= self.start]
        result = self._metrics(ret, evidence["cost_paid"], int(targets.notna().any(axis=1).sum()))
        from backtest.bt_report import evaluate_acceptance
        result.update(execution=evidence, acceptance=evaluate_acceptance(ret, execution=evidence))
        return result

    @staticmethod
    def _build_score(closes, direction, eligible=None):
        panels = {}
        for name, sign in direction.items():
            if sign == 0 or name not in FACTOR_FUNCS:
                continue
            raw = FACTOR_FUNCS[name](closes.astype(float))  # ★向量化：整矩阵一次算
            panels[name] = raw * sign
        score = pd.DataFrame(0.0, index=closes.index, columns=closes.columns)
        for name, p in panels.items():
            score = score + (p.where(eligible) if eligible is not None else p).rank(axis=1, pct=True)
        return score / max(len(panels), 1)

    @staticmethod
    def _metrics(ret_net, cost, n_months):
        """统一指标口径（委托 backtest/core 的 compute_metrics），保留旧字段名供调用方兼容。"""
        m = compute_metrics(ret_net)
        return {"total": m.get("total_return", 0.0),
                "annual": m.get("annual_return", 0.0),
                "max_dd": m.get("max_drawdown", 0.0),
                "sharpe": m.get("sharpe", 0.0),
                "turnover_cost": cost, "n_months": n_months, "returns": ret_net}

    def run_comparison(self, codes, limit=100):
        """跑对比：等权基准 vs 反转+低波 vs 分类策略（三池）"""
        print(f"加载数据（限 {limit} 只）...")
        panel, closes = self.load_panel_full(codes[:limit])
        if panel is None or closes is None:
            print("数据不足")
            return
        print(f"面板: {closes.shape[0]} 天 × {closes.shape[1]} 只")
        bench_ret = closes.pct_change(fill_method=None).mean(axis=1).loc[closes.index.astype(str) >= self.start].fillna(0)
        print(f"\n{'策略':<22s} {'年化':>8s} {'回撤':>8s} {'夏普':>7s}")
        print("-" * 50)
        self._print_metrics("等权基准", bench_ret)

        reversal = CFG.get("factors", {}).get("direction", {})
        try:
            p = self._execution_panels(panel, closes)
            r = self.backtest_direction(closes, reversal, opens=p["open"], highs=p["high"],
                                        lows=p["low"], volumes=p["volume"], precloses=p["preclose"], is_st=p["is_st"])
            print(f"{'反转+低波(方向化)':<20s} {r['annual']:>8.1%} {r['max_dd']:>8.1%} {r['sharpe']:>7.2f}")
        except Exception as e:
            print(f"反转失败: {e}")

        try:
            r = self.backtest_classified(panel, closes, use_mv_pool=True,
                                         use_breakout=True, mv_map=self._load_mv_map())
            print(f"{'分类策略(三池,分池+确认)':<20s} {r['annual']:>8.1%} {r['max_dd']:>8.1%} {r['sharpe']:>7.2f}")
        except Exception as e:
            print(f"分类策略失败: {e}")

    @staticmethod
    def _print_metrics(name, ret):
        eq = (1 + ret).cumprod()
        total = eq.iloc[-1] - 1
        annual = (1 + total) ** (252 / max(len(ret), 1)) - 1
        dd = ((eq - eq.cummax()) / eq.cummax()).min()
        sharpe = ret.mean() / ret.std() * np.sqrt(252) if ret.std() > 0 else 0
        print(f"{name:<22s} {annual:>8.1%} {dd:>8.1%} {sharpe:>7.2f}")


def main():
    ap = argparse.ArgumentParser(description="M5 回测引擎（全链路）")
    ap.add_argument("--start", default="2020-01-01")
    ap.add_argument("--end", default="2025-12-31")
    ap.add_argument("--topn", type=int, default=10)
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--mode", default="comparison", choices=["comparison", "classified", "direction"],
                    help="回测模式：comparison 对比 / classified 分类策略 / direction 方向化")
    args = ap.parse_args()

    import sqlite3
    con = sqlite3.connect((CACHE_DIR / "bars.db").resolve().as_uri() + "?mode=ro", uri=True)
    codes = [r[0] for r in con.execute(
        "SELECT DISTINCT code FROM daily_bar WHERE code NOT LIKE 'sh.%' AND code NOT LIKE 'sz.%'")]
    con.close()
    print(f"缓存股票: {len(codes)} 只")

    eng = BtEngine(topn=args.topn, start=args.start, end=args.end)

    if args.mode == "direction":
        panel, closes = eng.load_panel_full(codes[:args.limit])
        p = eng._execution_panels(panel, closes)
        r = eng.backtest_direction(closes, CFG.get("factors", {}).get("direction", {}),
                                   opens=p["open"], highs=p["high"], lows=p["low"],
                                   volumes=p["volume"], precloses=p["preclose"], is_st=p["is_st"])
        print(f"反转+低波: 年化 {r['annual']:.1%} 回撤 {r['max_dd']:.1%} 夏普 {r['sharpe']:.2f}")
    elif args.mode == "classified":
        panel, closes = eng.load_panel_full(codes[:args.limit])
        r = eng.backtest_classified(panel, closes, use_mv_pool=True, use_breakout=True,
                                    mv_map=eng._load_mv_map())
        print(f"分类策略: 年化 {r['annual']:.1%} 回撤 {r['max_dd']:.1%} 夏普 {r['sharpe']:.2f}")
    else:
        eng.run_comparison(codes, limit=args.limit)


if __name__ == "__main__":
    main()

