# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""risk/beneish.py — Beneish M-Score 财务造假检测（外包 AI · 2026-08-08）

★定位：风控层 R6 红旗（权重最高）。识别财务操纵（利润操纵/应计异常/营收膨胀）。

学术标准（M. Daniel Beneish, 1999）8 指标：
  DSRI 应收账款指数 = 应收/收入(t) ÷ 应收/收入(t-1)
  GMI  毛利率指数   = 毛利率(t-1) ÷ 毛利率(t)          （>1 = 毛利率恶化 → 操纵动机↑）
  AQI  资产质量指数 = 非流动资产剔除后资产占比变化
  SGI  销售增长指数 = 收入(t) ÷ 收入(t-1)               （>1.2 高增长压力↑）
  DEPI 折旧指数     = 折旧率(t-1) ÷ 折旧率(t)
  SGAI 销售管理费用指数 = (销售+管理费用)/收入(t) ÷ (销售+管理费用)/收入(t-1)
  LVGI 杠杆指数     = 负债率(t) ÷ 负债率(t-1)           （>1 杠杆上升 → 盈余管理动机↑）
  TATA 总应计/总资产 = (净利 - 经营现金流)/总资产        （越高应计利润越多 → 操纵嫌疑↑）

  M = -4.84 + 0.92·DSRI + 0.528·GMI + 0.404·AQI + 0.892·SGI
            + 0.115·DEPI - 0.172·SGAI + 4.679·TATA - 0.327·LVGI
  阈值：M > -1.78 大概率操纵；-2.22 < M ≤ -1.78 中嫌疑；M ≤ -2.22 正常

★数据降级路径（当前 finance.db 只有利润表摘要，quality 表两期）：
  - 完整 8 指标需资产负债表明细（应收/存货/折旧/总资产/SG&A）→ 数据未入库
  - 降级 M-Score 用可算项近似：
      GMI  ← quality.gp_margin 两期比
      SGI  ← finance.sq_rev_yoy（单季收入同比，sgi = 1 + yoy）
      LVGI ← quality.liability_to_asset 两期比
      TATA ← cfo_to_np 代理：tata_proxy = max(0, 1 - cfo_to_np)（净利无现金支撑部分占比）
      DSRI/AQI/DEPI/SGAI 数据不足 → 置 0（中性），明确标注 mode='degraded'
  - 完整公式函数留好接口（beneish_full()），资产负债表入库后直接切换

输出：logs/beneish_report.json（批量）+ 单只模式；接入 risk/stock_risk.py 作为 R6

用法：
  python risk/beneish.py --code 000001.SZ      # 单只
  python risk/beneish.py --scan                 # 批量（统一公告日快照）
"""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from data.config import load_config

OUT = BASE / "logs" / "beneish_report.json"

# The formula coefficients are the published Beneish model, not a second policy.
C0 = -4.84
COEF = {"dsri": 0.920, "gmi": 0.528, "aqi": 0.404, "sgi": 0.892,
        "depi": 0.115, "sgai": -0.172, "tata": 4.679, "lvgi": -0.327}


def _policy(config=None):
    return config if config is not None else load_config("stock_risk", strict=True)["beneish"]


def _level(score, cfg):
    return "HIGH" if score > float(cfg["high"]) else ("WATCH" if score > float(cfg["watch"]) else "LOW")


def _ratio(cur, prev, lo=0.0, hi=10.0):
    """安全比值 + winsorize 截断（防极端值爆炸；标准 Beneish 也做 1%-99% 缩尾）"""
    if cur is None or prev is None or prev == 0:
        return None
    v = cur / prev
    if v != v or v in (float("inf"), float("-inf")):
        return None
    return max(lo, min(v, hi))


def _tata_proxy(cfo_to_np, roe, cfg):
    """TATA 代理（★量纲校准 2026-08-08）：
    真实 TATA = (净利-经营现金流)/总资产 ≈ (1 - cfo_to_np) × ROE
    （ROE = 净利/净资产，总资产 ≈ 净资产×(1+负债率)，用 ROE 做规模因子近似）
    cfo_to_np ≥ 1（现金覆盖净利）→ 应计≈0；cfo 越负应计越高
    """
    if cfo_to_np is None:
        return None
    if cfo_to_np >= 1.0:
        return 0.0
    scale = max(0.0, min(roe or 0.0, float(cfg["maximum_roe"])))          # ROE 截断 0~50%
    t = (1.0 - cfo_to_np) * scale
    return round(max(0.0, min(t, float(cfg["maximum_tata"]))), 4)


def beneish_degraded(gp_cur, gp_prev, liab_cur, liab_prev, cfo_cur, sgi, roe_cur=None, *, config=None) -> dict:
    """降级 M-Score（现有数据可算项）→ {m_score, level, components} 或 None（关键项缺失）"""
    cfg = _policy(config)
    comp = {}
    gmi = _ratio(gp_prev, gp_cur, float(cfg["ratio_minimum"]), float(cfg["ratio_maximum"])) if gp_cur is not None else None  # 毛利率(t-1)/毛利率(t)
    comp["gmi"] = round(gmi, 4) if gmi is not None else None
    lvgi = _ratio(liab_cur, liab_prev, float(cfg["ratio_minimum"]), float(cfg["ratio_maximum"])) if liab_cur is not None else None  # 负债率(t)/负债率(t-1)
    comp["lvgi"] = round(lvgi, 4) if lvgi is not None else None
    comp["sgi"] = round(sgi, 4) if sgi is not None else None
    comp["tata"] = _tata_proxy(cfo_cur, roe_cur, cfg)
    # 数据不足标注（DSRI/AQI/DEPI/SGAI 当前不可得）
    for k in ("dsri", "aqi", "depi", "sgai"):
        comp[k] = None

    # 至少要有 tata 才能算（TATA 系数最高，缺它结果无意义）
    if comp["tata"] is None:
        return None
    m = C0
    for k, coef in COEF.items():
        v = comp[k]
        if v is not None:
            m += coef * v
    level = _level(m, cfg)
    missing = [k for k in comp if comp[k] is None]
    return {
        "m_score": round(m, 4),
        "level": level,
        "mode": "degraded",
        "components": comp,
        "missing": missing,
        "note": "降级 M-Score：GMI/SGI/LVGI/TATA 近似，DSRI/AQI/DEPI/SGAI 数据不足置中性"
                if missing else "降级 M-Score（全部可算项）",
    }


def beneish_full(components: dict, *, config=None) -> dict:
    """完整公式（8 指标齐全时用；资产负债表入库后启用）→ {m_score, level}"""
    cfg = _policy(config)
    m = C0
    for k, coef in COEF.items():
        v = components.get(k)
        if v is None:
            return None
        m += coef * v
    level = _level(m, cfg)
    return {"m_score": round(m, 4), "level": level, "mode": "full", "components": components}


def _from_risk(row):
    result = dict(row.get("beneish") or {"level": None, "m_score": None,
                  "mode": "unavailable", "components": {}, "note": "可靠公告日证据不足"})
    result.update(code=row["code"], period=row.get("period"), evidence=row.get("evidence", {}))
    return result


def check_one(code: str, as_of=None, *, cache_dir=None) -> dict:
    """Compatibility entry point; use exactly the scan/card/gate PIT snapshot."""
    from risk.stock_risk import check_one as risk_check
    return _from_risk(risk_check(code, as_of, cache_dir=cache_dir))


def compute_map(period=None, *, as_of=None, cache_dir=None) -> dict:
    """Read-only batch. Legacy period filters results, never selects future input."""
    from risk.stock_risk import risk_snapshot
    rows = risk_snapshot(as_of=as_of, cache_dir=cache_dir)["by_code"]
    return {code: _from_risk(row) for code, row in rows.items()
            if period is None or row.get("period") == period}


def scan_all(as_of=None, *, persist=True, cache_dir=None) -> dict:
    """Only this explicit report command persists the compatibility artifact."""
    from data.pipeline_runtime import atomic_json
    from risk.stock_risk import risk_snapshot
    snapshot = risk_snapshot(as_of=as_of, cache_dir=cache_dir)
    results = [_from_risk(row) for row in snapshot["by_code"].values()]
    cfg = _policy()
    out = {"date": snapshot["date"], "version": snapshot["version"], "mode": "degraded",
           "evidence": snapshot["evidence"],
           "stats": {"total": len(results), **{level: sum(r.get("level") == level for r in results)
                     for level in ("HIGH", "WATCH", "LOW")},
                     "NO_DATA": sum(r.get("level") is None for r in results)},
           "thresholds": {"M_HIGH": cfg["high"], "M_WATCH": cfg["watch"]},
           "results": sorted(results, key=lambda r: -(r.get("m_score") if r.get("m_score") is not None else -999))}
    if persist:
        atomic_json(OUT, out)
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Beneish M-Score（降级版）")
    ap.add_argument("--code", type=str, default=None)
    ap.add_argument("--scan", action="store_true")
    ap.add_argument("--date")
    args = ap.parse_args()
    if args.code:
        r = check_one(args.code, args.date)
        print(json.dumps(r, ensure_ascii=False, indent=1))
    elif args.scan:
        r = scan_all(args.date)
        print(f"Beneish 批量扫描: {r['stats']}")
        print("\nHIGH 嫌疑 Top 10:")
        for x in [x for x in r["results"] if x["level"] == "HIGH"][:10]:
            print(f"  {x['code']} M={x['m_score']:.4f} {x['note'][:30]}")
        print(f"\n已存 {OUT}")
    else:
        ap.print_help()
