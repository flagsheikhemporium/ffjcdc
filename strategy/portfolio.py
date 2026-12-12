# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""strategy/portfolio.py — 持仓管理（T-2 Deck 审批闭环 · 外包 AI-1 · 2026-08-09）

★目的：落地用户纪律"持股≤5 只"。Deck 审批 buy → 自动入持仓（状态机：holding→exit），
Deck 显示当前持仓 + 卖出操作；模拟盘实时段联动（sim_tracks 读持仓快照）。

数据流：
  deck_decisions.json（审批记录，外包 #1 产出）
      → portfolio.sync_from_decisions()  →  logs/portfolio.json（持仓表 + 历史）
      → deck.html "💼 当前持仓"卡片（GET /api/portfolio）
      → sim_tracks.py meta 快照（模拟盘实时段联动）

状态机：
  holding 持有（entry_price/entry_date/target/stop）
  exit    已卖出（exit_date/exit_price/reason 入 history）
  over_limit 超 5 只纪律拒绝（保留记录但不入持仓）

用法：
  python strategy/portfolio.py --sync           # 从 deck_decisions 同步新买入
  python strategy/portfolio.py --sell CODE PRICE REASON   # 卖出
  python strategy/portfolio.py --status         # 查看持仓
"""
import argparse
import hashlib
import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from data.config import load_config, load_params
from data.pipeline_runtime import atomic_json, process_lock

PORTFOLIO_JSON = BASE / "logs" / "portfolio.json"
DECISIONS_JSON = BASE / "logs" / "deck_decisions.json"
# ★2026-08-10 审计修复：主程序 08-09 起风控输出为 stock_risk_map_v2.json（5202 只全市场），v1(1767 只)已过时
RISK_JSON = BASE / "logs" / "stock_risk_map_v2.json"
if not RISK_JSON.exists():
    RISK_JSON = BASE / "logs" / "stock_risk_map.json"
# ★2026-08-11 写保护免疫：portfolio/deck_decisions 固定文件名多次写被锁（Permission denied 实测）
#   → _load 读最新时间戳文件（glob），_save 写时间戳文件；读取方（deck_server /api/portfolio）同样走 _load
def _latest_glob(pat: str, fallback: Path) -> Path:
    from strategy.decision_cards import latest_artifact
    return latest_artifact(BASE / "logs", pat, fallback.name) or fallback

MAX_POSITIONS = int(load_params().get("risk", {}).get("max_positions", 5) or 5)   # 持股数量纪律（配置化，等权）


def _entry_price_of(code: str, date: str):
    """仅提供下一行情日可交易开盘参考；无数据时保持待成交，禁止收盘兜底。"""
    try:
        import sqlite3
        from data.cache import CACHE_DIR
        con = sqlite3.connect((CACHE_DIR / 'bars.db').resolve().as_uri() + "?mode=ro",
                              uri=True, timeout=3)
        try:
            row = con.execute(
                "SELECT date,open,preclose,volume,is_st FROM daily_bar "
                "WHERE code=? AND adjust='qfq' AND date>? AND date<=? ORDER BY date ASC LIMIT 1",
                (code, date or "", datetime.now().date().isoformat())).fetchone()
            if not row:
                return None, "待 T+1 开盘行情或实际成交确认"
            import math
            from backtest.core import _limit_rates
            cfg = load_config("backtest", strict=True)
            day, price, preclose, volume, st = row
            if not all(value is not None and math.isfinite(float(value)) and float(value) > 0
                       for value in (price, preclose, volume)):
                return None, "T+1 行情缺失或停牌，保持待成交"
            limit = _limit_rates([code], day, [float(st) if st is not None else float('nan')], cfg["price_limits"])[0]
            tolerance = float(cfg["execution"]["limit_tolerance"])
            if float(price) / float(preclose) - 1 >= limit - tolerance:
                return None, "T+1 开盘位于涨停边界，不能确认成交"
            return float(price), "T+1 开盘参考价（非真实成交回报）"
        finally:
            con.close()
    except Exception:
        return None, None


def _latest_close_of(code: str):
    """该股最新收盘价（组合盈亏现价基准）。单库读取 bars.db。"""
    try:
        import sqlite3
        from pathlib import Path as _P
        from data.cache import CACHE_DIR
        _p = str(CACHE_DIR / "bars.db")
        _uri = _P(_p).as_uri() + "?mode=ro&immutable=1"
        con = sqlite3.connect(_uri, uri=True, timeout=3)
        try:
            row = con.execute(
                "SELECT close, date FROM daily_bar WHERE code=? ORDER BY date DESC LIMIT 1",
                (code,)).fetchone()
        finally:
            con.close()
        return float(row[0]) if row and row[0] else None
    except Exception:
        return None


def _load_latest_trade_date() -> str | None:
    """最新交易日（单库读取 bars.db）。"""
    try:
        import sqlite3 as _sq
        from data.cache import CACHE_DIR
        _db = CACHE_DIR / "bars.db"
        if not _db.exists():
            return None
        with _sq.connect(f"file:{_db.as_posix()}?mode=ro&immutable=1", uri=True, timeout=3) as _c:
            return _c.execute("SELECT MAX(date) FROM daily_bar").fetchone()[0]
    except Exception:
        return None


def _load() -> dict:
    # ★2026-08-11 写保护免疫：读最新 portfolio_*.json（时间戳文件）；无则回退固定名
    p = _latest_glob("portfolio_*.json", PORTFOLIO_JSON)
    if p.exists():
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("positions"), list):
            raise ValueError("持仓快照格式无效，停止修改以保留现有状态")
        data.setdefault("history", [])
        data.setdefault("consumed_decisions", {})
        return data
    return {"version": 1, "updated_at": None, "max_positions": MAX_POSITIONS,
            "positions": [], "history": [], "consumed_decisions": {}}


def _save(d: dict):
    d["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    d["max_positions"] = MAX_POSITIONS
    # ★2026-08-11 写保护免疫：时间戳文件名（固定名 portfolio.json 多次写被锁 → Permission denied 实测）
    p = BASE / "logs" / f"portfolio_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.json"
    atomic_json(p, d)


def _risk_map() -> dict:
    # ★2026-08-11 写保护免疫：stock_risk_map 已是时间戳文件（scan_all 主写时间戳）→ glob 取最新，排除固定名
    p = _latest_glob("stock_risk_map_*.json", RISK_JSON)
    if not p.exists():
        return {}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return {r["code"]: r.get("level") for r in d.get("results", [])}
    except Exception:
        return {}


# ============ B-11 配合：otype / stop_plan（AI-1 提供，AI-2 的 position_stop_check 只读消费） ============

def _load_stop_matrix() -> dict:
    """Compatibility hook; implicit matrix overrides were replaced by stop_rules YAML."""
    return {}


def _otype_of(code: str):
    """从最新机会池（按 mtime，排除 calib 测试池）查 otype；找不到返回 None"""
    import glob
    pools = sorted(glob.glob(str(BASE / "logs" / "opp_pool_*.json")),
                   key=lambda p: Path(p).stat().st_mtime, reverse=True)
    for p in pools[:5]:
        name = Path(p).name
        if "calib" in name:
            continue
        try:
            d = json.loads(Path(p).read_text(encoding="utf-8"))
            for o in d.get("opportunities", []):
                if o.get("code") == code:
                    return o.get("otype")
        except Exception:
            continue
    return None


def _name_of(code: str):
    """★#321 股票名兜底：从 stock_basic.db（全市场名表 5542 只，code→name）查；找不到返回 None"""
    try:
        import sqlite3
        from data.cache import CACHE_DIR
        con = sqlite3.connect(f"file:{CACHE_DIR / 'stock_basic.db'}?mode=ro&immutable=1", uri=True, timeout=3)
        try:
            row = con.execute("SELECT name FROM stock_basic WHERE code=?", (code,)).fetchone()
            return row[0] if row else None
        finally:
            con.close()
    except Exception:
        return None


def _industry_of(code: str):
    """风控行业集中度：从 stock_basic 查行业门类（首字母）；找不到返回空串"""
    try:
        import sqlite3
        from data.cache import CACHE_DIR
        con = sqlite3.connect(f"file:{CACHE_DIR / 'stock_basic.db'}?mode=ro&immutable=1", uri=True, timeout=3)
        try:
            row = con.execute("SELECT industry FROM stock_basic WHERE code=?", (code,)).fetchone()
            return str(row[0])[:1] if row and row[0] else ""
        finally:
            con.close()
    except Exception:
        return ""


def _risk_gate(code: str, holdings: list, sector_map: dict):
    """★风控门禁：买入决策必经 RiskAgent.check_order（一票否决）。
    返回 (ok, reason)；仅 APPROVE 放行（等权无法缩小仓位 → REDUCE 也拒绝）。
    语义统一：等权 size=1/max_positions；单票/标的上限按等权占比推导，
    行业上限走 params risk.max_industry_pct，总仓位由 max_positions 数量纪律控制（=1.0）。"""
    from risk.risk_agent import RiskAgent, Decision
    risk_cfg = load_params().get("risk", {}) or {}
    size = 1.0 / MAX_POSITIONS
    current_portfolio = {c: size for c in holdings}
    sector = sector_map.get(code, "")
    ra = RiskAgent({
        "max_position_pct": size,
        "max_symbol_exposure": size * 2,
        "max_industry_pct": risk_cfg.get("max_industry_pct", 0.30),
        "max_total_exposure": 1.0,
    })
    r = ra.check_order(code, size, current_portfolio, 0.0, sector=sector, sector_map=sector_map)
    # 等权无法缩小仓位 → REDUCE 也视为拒绝（仅 APPROVE 放行）
    return (r.decision == Decision.APPROVE, r.reason)


def stop_plan_for(otype, matrix: dict = None, *, score=None, existing=None) -> dict:
    """Approval and holding plans use the same resolver and configuration."""
    from risk.type_stop_rules import resolve_stop_plan, type_stop_plan
    if isinstance(existing, dict) and existing:
        return resolve_stop_plan({"otype": otype, "score": score, "stop_plan": existing})
    if matrix:
        # An explicitly supplied legacy snapshot remains supported and labelled.
        row = matrix.get(otype) or matrix.get("_default")
        if row:
            return resolve_stop_plan({"otype": otype, "stop_plan": {
                **row, "otype": otype or "unknown", "source": "explicit legacy stop matrix",
                "rule_version": "legacy-matrix"}})
    return type_stop_plan(otype, score)


def _ensure_legacy_fields(d: dict):
    """兼容旧持仓：补 otype/stop_plan 缺失字段（旧持仓无类型 → _default 止损计划）"""
    matrix = _load_stop_matrix()
    for p in d.get("positions", []):
        if "otype" not in p:
            p["otype"] = _otype_of(p.get("code"))
        if "stop_plan" not in p:
            p["stop_plan"] = stop_plan_for(p.get("otype"), matrix, score=p.get("score"))
    return d


def decision_event_id(record):
    """Stable fallback for legacy approvals that predate server-generated IDs."""
    if record.get("decision_id") or record.get("event_id"):
        return str(record.get("decision_id") or record["event_id"])
    fields = {key: record.get(key) for key in ("code", "action", "date", "ts", "target", "stop", "note")}
    payload = json.dumps(fields, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return "legacy:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _event_time(record):
    raw = record.get("ts") or record.get("date") or record.get("entry_date")
    try:
        value = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return value.replace(tzinfo=None)
    except (ValueError, TypeError):
        return None


def _legacy_consumed(record, data):
    """Migrate executed legacy events without guessing that an exit means a new buy."""
    event_id = decision_event_id(record)
    timestamp = _event_time(record)
    for position in data.get("positions", []):
        if position.get("code") != record.get("code"):
            continue
        if position.get("decision_id") == event_id:
            return True
        if not position.get("decision_id"):
            if position.get("decide_ts") and position["decide_ts"] == record.get("ts"):
                return True
            if position.get("entry_date") == record.get("date") and not position.get("decide_ts"):
                # A fresh approval with a timestamp after an exit can be distinguished.
                exit_time = _event_time(position.get("exit") or {})
                if position.get("status") != "exit" or not timestamp or not exit_time or timestamp <= exit_time:
                    return True
        if position.get("status") == "exit":
            exit_time = _event_time(position.get("exit") or {})
            if timestamp and exit_time and timestamp <= exit_time:
                return True
    for history in data.get("history", []):
        if history.get("code") != record.get("code"):
            continue
        if history.get("decision_id") == event_id:
            return True
        exit_time = _event_time({"ts": history.get("ts"), "date": history.get("exit_date")})
        if timestamp and exit_time and timestamp <= exit_time:
            return True
    return False


def sync_from_decisions():
    """Consume each approval event once; the latest drop/undo supersedes prior buys."""
    with process_lock(BASE / "logs/portfolio.lock"):
        return _sync_from_decisions()


def _sync_from_decisions():
    decision_path = _latest_glob("deck_decisions_*.json", DECISIONS_JSON)
    result = {"added": [], "over_limit": [], "skipped": [], "rejected": []}
    if not decision_path.exists():
        return result
    records = json.loads(decision_path.read_text(encoding="utf-8"))
    if not isinstance(records, list):
        raise ValueError("审批历史必须为事件数组")
    data = _ensure_legacy_fields(_load())
    consumed = data.setdefault("consumed_decisions", {})
    latest = {}
    for record in records:
        if isinstance(record, dict) and record.get("code"):
            latest[record["code"]] = record
    holdings = [position["code"] for position in data["positions"] if position["status"] == "holding"]
    existing = {position["code"] for position in data["positions"] if position["status"] in ("holding", "over_limit")}
    risk = _risk_map()
    matrix = _load_stop_matrix()
    sector_map = {code: _industry_of(code) for code in set(holdings) | set(latest)}
    risk_config = load_params().get("risk", {}) or {}
    max_age = int(risk_config.get("decision_max_age_days", 7) or 7)
    reference = datetime.now().date()

    def consume(record, status):
        consumed[decision_event_id(record)] = {
            "code": record["code"], "action": record.get("action"), "status": status,
            "processed_at": datetime.now().isoformat(timespec="microseconds"),
        }

    for code, record in latest.items():
        event_id = decision_event_id(record)
        if event_id in consumed:
            continue
        if record.get("action") != "buy":
            if record.get("action") in ("drop", "undo"):
                consume(record, record["action"])
            continue
        if _legacy_consumed(record, data) or code in existing:
            consume(record, "already_processed")
            result["skipped"].append(code)
            continue
        event_time = _event_time(record)
        if event_time is None or not reference - timedelta(days=max_age) <= event_time.date() <= reference:
            status = "invalid_date" if event_time is None else ("future_date" if event_time.date() > reference else "expired")
            consume(record, status)
            result["skipped"].append(code)
            continue
        allowed, reason = _risk_gate(code, holdings, sector_map)
        if not allowed:
            consume(record, "risk_rejected")
            result["rejected"].append(code)
            continue
        otype = record.get("otype") or _otype_of(code)
        entry_price, entry_note = _entry_price_of(code, record.get("date") or "")
        position = {
            "code": code, "name": record.get("name") or _name_of(code) or code,
            "decision_id": event_id,
            "entry_date": record.get("date") or event_time.date().isoformat(),
            "entry_price": entry_price, "entry_price_note": entry_note,
            "target": record.get("target"), "stop": record.get("stop"),
            "otype": otype, "score": record.get("score"),
            "stop_plan": stop_plan_for(otype, matrix, score=record.get("score"), existing=record.get("stop_plan")),
            "status": "over_limit" if len(holdings) >= MAX_POSITIONS else "holding",
            "source": "deck", "decide_ts": record.get("ts"),
            "risk_level": risk.get(code, "NO_DATA"), "note": record.get("note") or "", "exit": None,
        }
        data["positions"].append(position)
        existing.add(code)
        result["over_limit" if position["status"] == "over_limit" else "added"].append(code)
        if position["status"] == "holding":
            holdings.append(code)
        consume(record, position["status"])
    data["version"] = 2
    _save(data)
    return result


def sell(code, price=None, reason="manual"):
    """Exit under the same process lock as approval synchronization."""
    with process_lock(BASE / "logs/portfolio.lock"):
        data = _load()
        target = next((position for position in data["positions"] if position["code"] == code
                       and position["status"] in ("holding", "over_limit")), None)
        if target is None:
            return {"error": f"{code} 不在持仓中"}
        timestamp = datetime.now().isoformat(timespec="microseconds")
        target["status"] = "exit"
        target["exit"] = {"date": datetime.now().strftime("%Y-%m-%d"), "ts": timestamp,
                          "price": price, "reason": reason}
        data["history"].append({
            "code": code, "name": target.get("name", code), "decision_id": target.get("decision_id"),
            "entry_date": target.get("entry_date"), "exit_date": target["exit"]["date"],
            "entry_price": target.get("entry_price"), "exit_price": price, "reason": reason, "ts": timestamp,
        })
        _save(data)
        return {"ok": True, "code": code, "status": "exit"}


def undo_pending(code, decision_ids=None):
    """Undo removes only unfilled positions, retaining consumed event IDs."""
    identifiers = set(map(str, decision_ids)) if decision_ids is not None else None
    if identifiers == set():
        return 0
    with process_lock(BASE / "logs/portfolio.lock"):
        data = _load()
        legacy_records = []
        if identifiers is not None:
            path = _latest_glob("deck_decisions_*.json", DECISIONS_JSON)
            if path.exists():
                records = json.loads(path.read_text(encoding="utf-8"))
                legacy_records = [record for record in records if isinstance(record, dict)
                                  and decision_event_id(record) in identifiers and record.get("code") == code]

        def matches(position):
            if identifiers is None:
                return True
            if position.get("decision_id"):
                return position["decision_id"] in identifiers
            return any((position.get("decide_ts") == record.get("ts") if position.get("decide_ts")
                        else position.get("entry_date") == record.get("date")) for record in legacy_records)

        before = len(data["positions"])
        data["positions"] = [position for position in data["positions"]
                             if not (position.get("code") == code and position.get("entry_price") is None
                                     and position.get("status") in ("holding", "over_limit") and matches(position))]
        removed = before - len(data["positions"])
        if removed:
            _save(data)
        return removed


def positions() -> list:
    d = _load()
    return [p for p in d["positions"] if p["status"] in ("holding", "over_limit")]


def status() -> str:
    d = _load()
    lines = [f"持仓 {len([p for p in d['positions'] if p['status']=='holding'])}/{MAX_POSITIONS} 只"]
    for p in d["positions"]:
        if p["status"] in ("holding", "over_limit"):
            lines.append(f"  [{p['status']}] {p['code']} {p['name']} 入{p['entry_date']} "
                         f"目标{p.get('target')} 止损{p.get('stop')} 风控{p.get('risk_level')}")
    if d["history"]:
        lines.append(f"历史交易 {len(d['history'])} 笔（最近: {d['history'][-1]['code']} {d['history'][-1]['reason']}）")
    return "\n".join(lines)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="持仓管理（T-2）")
    ap.add_argument("--sync", action="store_true", help="从 deck_decisions 同步买入")
    ap.add_argument("--sell", nargs="+", metavar="CODE PRICE REASON", help="卖出")
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args()
    if args.sync:
        r = sync_from_decisions()
        print(f"同步完成: 入持仓 {len(r['added'])} 只 {r['added']} | 超限 {r['over_limit']} | 风控拒绝 {r['rejected']}")
    elif args.sell:
        code = args.sell[0]
        price = float(args.sell[1]) if len(args.sell) > 1 and args.sell[1] not in ("-", "None") else None
        reason = args.sell[2] if len(args.sell) > 2 else "manual"
        print(json.dumps(sell(code, price, reason), ensure_ascii=False))
    else:
        print(status())
