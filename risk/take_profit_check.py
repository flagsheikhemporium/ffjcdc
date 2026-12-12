# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""只读持仓止盈检查；预警属于成功结果，数据/运行错误单独留证。

规则来自 config/portfolio.yaml(.example)，仅读取统一持仓/审批/候选入口。
输出 logs/take_profit_signals_<timestamp>.json，不修改持仓或提交交易。
"""
import argparse
import json
import math
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from data.config import load_config, resolve_cache_dir
from data.pipeline_runtime import atomic_json
from strategy import portfolio
from strategy.decision_cards import latest_artifact, latest_decisions, read_artifact

OUT_DIR = BASE / "logs"
_stock_name_cache = {}


def _config():
    cfg = load_config("portfolio", strict=True).get("take_profit")
    if not isinstance(cfg, dict) or not isinstance(cfg.get("rules"), dict):
        raise ValueError("portfolio.take_profit 配置缺失或无效")
    for key in ("lookback_bars", "minimum_bars"):
        value = cfg.get(key)
        if isinstance(value, bool) or int(value) != float(value) or int(value) <= 0:
            raise ValueError(f"take_profit.{key} 必须是正整数")
    if int(cfg["lookback_bars"]) < int(cfg["minimum_bars"]):
        raise ValueError("止盈回看长度小于最低K线数量")
    if not math.isfinite(float(cfg["time_return_ceiling"])):
        raise ValueError("止盈时间收益阈值必须有限")
    if not isinstance(cfg.get("position_statuses"), list):
        raise ValueError("止盈持仓状态配置无效")
    for rule in [cfg.get("default"), *cfg["rules"].values()]:
        if not isinstance(rule, dict):
            raise ValueError("止盈规则必须为对象")
        for key in ("target_pct", "pullback_pct", "time_weeks"):
            if not math.isfinite(float(rule[key])) or float(rule[key]) < 0:
                raise ValueError(f"止盈规则 {key} 无效")
    return cfg


def _latest_bars(code: str, n: int = None) -> pd.DataFrame:
    """最新 qfq 日线，只读且包含 WAL 中已提交的数据。"""
    n = int(_config()["lookback_bars"]) if n is None else n
    uri = (resolve_cache_dir() / "bars.db").resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=3)
    try:
        df = pd.read_sql_query(
            "SELECT date,open,high,low,close FROM daily_bar "
            "WHERE code=? AND adjust='qfq' ORDER BY date DESC LIMIT ?", con, params=(code, n))
    finally:
        con.close()
    return df.sort_values("date").reset_index(drop=True)


def _lookup_otype(code: str) -> dict:
    """仅使用最新审批状态及最新候选快照，不回溯已撤回的 buy。"""
    code = str(code or "").strip().upper()
    decision = latest_decisions(BASE).get(code) or {}
    if decision.get("action") == "buy" and decision.get("otype"):
        return {"otype": decision.get("otype"), "upside_est": decision.get("upside_est"),
                "score": decision.get("score"), "src": "latest_decisions"}
    path = latest_artifact(BASE / "logs", "pitch_v2_*.json", "pitch_v2.json")
    if path is None:
        return {}
    payload = read_artifact(path)
    if not isinstance(payload, dict) or not isinstance(payload.get("pitch", []), list):
        raise ValueError(f"最新候选快照格式无效：{path.name}")
    for item in payload.get("pitch", []):
        if isinstance(item, dict) and str(item.get("code") or "").strip().upper() == code:
            return {"otype": item.get("otype"), "upside_est": item.get("upside_est"),
                    "score": item.get("score"), "src": path.name}
    return {}


def _stock_name(code: str) -> str:
    path = resolve_cache_dir() / "stock_basic.db"
    key = str(path)
    if key not in _stock_name_cache:
        try:
            con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
            try:
                _stock_name_cache[key] = dict(con.execute("SELECT code,name FROM stock_basic").fetchall())
            finally:
                con.close()
        except Exception:
            _stock_name_cache[key] = {}
    return _stock_name_cache[key].get(code, code)


def check_position(pos: dict, config=None) -> dict:
    """单持仓检查，保留原矩阵数值、绝对收益口径及触发优先级。"""
    cfg = config if config is not None else _config()
    code = str(pos.get("code") or "").strip().upper()
    if not code:
        raise ValueError("持仓代码缺失")
    otype = pos.get("otype")
    info = _lookup_otype(code) if not otype else {}
    otype = otype or info.get("otype")
    rule = cfg["rules"].get(otype or "", cfg["default"])
    name = pos.get("name") or ""
    if not name or name == code:
        name = _stock_name(code)
    out = {"code": code, "name": name, "otype": otype or "unknown",
           "entry_date": pos.get("entry_date"), "status": "holding", "signals": [], "tp": rule,
           "metadata_source": info.get("src") or "portfolio"}
    # A holding without a confirmed/reference fill is pending, never a guessed trade.
    if pos.get("entry_price") is None:
        out.update(status="pending", entry_price=None, assessment_complete=False,
                   reason="入场价缺失或待成交，止盈不可评估")
        out["signals"].append({"type": "info", "msg": out["reason"]})
        return out
    entry_price = float(pos["entry_price"])
    entry_date = str(pos.get("entry_date") or "")
    try:
        datetime.strptime(entry_date, "%Y-%m-%d")
    except ValueError:
        out.update(status="unavailable", assessment_complete=False, error="入场日期缺失或无效，止盈不可评估")
        out["signals"].append({"type": "info", "msg": out["error"]})
        return out
    if not math.isfinite(entry_price) or entry_price <= 0:
        out.update(status="unavailable", assessment_complete=False, error="入场价格无效，止盈不可评估")
        out["signals"].append({"type": "info", "msg": out["error"]})
        return out
    bars = _latest_bars(code, int(cfg["lookback_bars"]))
    if len(bars) < int(cfg["minimum_bars"]):
        out.update(status="insufficient_data", error="K线不足，无法评估")
        out["signals"].append({"type": "info", "msg": out["error"]})
        return out
    bars_after = bars[bars["date"] >= entry_date]
    if bars_after.empty:
        out.update(status="unavailable", assessment_complete=False, error="缺少入场后行情，止盈不可评估")
        out["signals"].append({"type": "info", "msg": out["error"]})
        return out
    close = float(bars.iloc[-1]["close"])
    max_high = float(bars_after["high"].max())
    if not all(math.isfinite(value) and value > 0 for value in (entry_price, close, max_high)):
        raise ValueError("买入价、最新收盘或持仓区间高价缺失/无效")
    ret = close / entry_price - 1
    pullback = (max_high - close) / max_high
    hold_days = max(0, (datetime.strptime(str(bars.iloc[-1]["date"]), "%Y-%m-%d") -
                       datetime.strptime(entry_date, "%Y-%m-%d")).days)
    weeks = hold_days / 7.0
    out.update({"entry_price": round(entry_price, 3), "close": round(close, 3),
                "ret": round(ret, 4), "max_high": round(max_high, 3),
                "pullback": round(pullback, 4), "hold_days": hold_days, "weeks": round(weeks, 1),
                "target_price": round(entry_price * (1 + rule["target_pct"]), 3),
                "tp_note": rule["note"], "data_date": str(bars.iloc[-1]["date"])})
    if ret >= rule["target_pct"]:
        out["signals"].append({"type": "target", "msg": f"🎯 目标价止盈：已赚 {ret:.0%} ≥ {rule['target_pct']:.0%}，建议落袋"})
    elif pullback >= rule["pullback_pct"] and ret > 0:
        out["signals"].append({"type": "pullback", "msg": f"🔔 移动止盈：从高点回撤 {pullback:.0%} ≥ {rule['pullback_pct']:.0%}，仍盈 {ret:.0%}，建议卖出"})
    elif weeks >= rule["time_weeks"] and ret < float(cfg["time_return_ceiling"]):
        out["signals"].append({"type": "time", "msg": f"⏰ 时间止盈：持有 {weeks:.0f} 周 ≥ {rule['time_weeks']} 周且仅 {ret:.0%}，建议退出换股"})
    else:
        target = round(entry_price * (1 + rule["target_pct"]), 2)
        out["signals"].append({"type": "hold", "msg": f"正常持有：止盈位 {target}（+{rule['target_pct']:.0%}），移动回撤 {rule['pullback_pct']:.0%}，已持 {weeks:.0f} 周"})
    return out


def run(*, demo=False):
    signals, errors = [], []
    try:
        cfg = _config()
        positions = cfg.get("demo_positions", []) if demo else [
            pos for pos in portfolio._load()["positions"]
            if pos.get("status") in cfg["position_statuses"]]
        if not isinstance(positions, list):
            raise ValueError("止盈持仓来源必须为数组")
        for pos in positions:
            try:
                signal = check_position(pos, config=cfg)
            except Exception as exc:
                signal = {"code": pos.get("code") if isinstance(pos, dict) else None,
                          "name": pos.get("name", "") if isinstance(pos, dict) else "",
                          "otype": pos.get("otype", "unknown") if isinstance(pos, dict) else "unknown",
                          "status": "error", "error": f"{type(exc).__name__}: {exc}", "signals": []}
            signals.append(signal)
            if signal.get("error"):
                errors.append({"code": signal.get("code"), "error": signal["error"]})
    except Exception as exc:
        errors.append({"error": f"{type(exc).__name__}: {exc}"})
    alerts = [s for s in signals if any(x["type"] in ("target", "pullback", "time") for x in s["signals"])]
    result = {"ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "status": "failed" if errors else "success",
              "n_positions": len(signals), "n_alerts": len(alerts), "positions": signals, "alerts": alerts,
              "n_pending": sum(row.get("status") == "pending" for row in signals),
              "errors": errors, "demo": demo}
    path = OUT_DIR / f"take_profit_signals_{datetime.now():%Y%m%d_%H%M%S_%f}.json"
    result["artifact"] = str(path)
    atomic_json(path, result)
    try:
        atomic_json(OUT_DIR / "take_profit_signals.json", result)
    except OSError:
        pass  # Timestamp artifact is authoritative when a legacy fixed file is locked.
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", action="store_true", help="从配置读取演示持仓，只读检查")
    args = parser.parse_args(argv)
    try:
        result = run(demo=args.demo)
    except Exception as exc:
        print(json.dumps({"status": "failed", "errors": [{"error": f"{type(exc).__name__}: {exc}"}]}, ensure_ascii=False))
        return 1
    print(f"止盈检查：{result['n_positions']} 持仓 · {result['n_alerts']} 触发 | {Path(result['artifact']).name}")
    for signal in result["positions"]:
        ret = signal.get("ret")
        ret_text = f"{ret:+.0%}" if ret is not None else "收益未知"
        for item in signal["signals"]:
            print(f"  {signal['code']} {str(signal['name'])[:6]}（{signal['otype']} {ret_text}）{item['msg']}")
    print(json.dumps({key: result[key] for key in ("status", "n_positions", "n_alerts", "errors", "artifact")}, ensure_ascii=False))
    return 0 if result["status"] == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
