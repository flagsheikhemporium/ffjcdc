"""One read-only risk snapshot shared by scans, cards and order gates.

Only the explicit CLI/report writer persists reports; unknown evidence is never
PASS. Financial inputs require actual version announcement dates.
"""
import argparse
from datetime import date, datetime
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import sys

BASE = Path(__file__).resolve().parent.parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from data.cache import CACHE_DIR
from data.config import load_config
from data.opportunity_financials import financial_snapshot, iso_day

QD_DB = str(CACHE_DIR / "finance_quality.db")
FIN_DB = str(CACHE_DIR / "finance.db")
OUT = BASE / "logs/stock_risk_map_v2.json"


def _num(value):
    try:
        number = float(value) if not isinstance(value, bool) else float("nan")
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _settings():
    cfg = load_config("stock_risk", strict=True)
    levels = cfg["levels"]
    if not 0 <= float(levels["watch"]) < float(levels["block"]) <= float(levels["maximum_score"]):
        raise ValueError("风险分级阈值异常")
    if not isinstance(cfg.get("red_flags"), dict) or not cfg["red_flags"]:
        raise ValueError("红旗规则缺失")
    for rule in cfg["red_flags"].values():
        if _num(rule.get("weight")) is None or rule["weight"] < 0:
            raise ValueError("红旗权重异常")
        if "beneish_level" not in rule and (rule.get("op") not in {"lt", "gt"} or _num(rule.get("val")) is None):
            raise ValueError("红旗阈值异常")
    if (any(_num(cfg["beneish"].get(k)) is None for k in ("watch", "high", "ratio_minimum", "ratio_maximum", "maximum_roe", "maximum_tata"))
            or not float(cfg["beneish"]["watch"]) < float(cfg["beneish"]["high"])
            or not 0 <= float(cfg["beneish"]["ratio_minimum"]) < float(cfg["beneish"]["ratio_maximum"])
            or min(float(cfg["beneish"][k]) for k in ("maximum_roe", "maximum_tata")) <= 0):
        raise ValueError("Beneish分级阈值异常")
    return cfg


def _no_data(code, reason, *, period=None, evidence=None):
    return {"code": code, "score": None, "level": "NO_DATA", "period": period,
            "flags": [{"id": "no_data", "desc": reason, "weight": 0}],
            "evidence": evidence or {"status": "unavailable", "reason": reason}}


def risk_policy():
    """Current model identity for checking saved approval evidence."""
    cfg = _settings()
    digest = hashlib.sha256(json.dumps(cfg, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return {"model_version": str(cfg["version"]), "configuration_sha256": digest}


def _check_row(code, period, roe, gp, cr, liab, cfo, m_level=None, *, config=None):
    """Pure compatibility evaluator; production callers attach PIT evidence."""
    cfg = config if config is not None else _settings()
    row = dict(zip(("roe_avg", "gp_margin", "current_ratio", "liability_to_asset", "cfo_to_np"),
                   map(_num, (roe, gp, cr, liab, cfo))))
    bounds = cfg["quality_bounds"]
    if ((row["liability_to_asset"] is not None and row["liability_to_asset"] > float(bounds["maximum_liability"]))
            or (row["gp_margin"] is not None and abs(row["gp_margin"]) > float(bounds["maximum_absolute_margin"]))):
        return _no_data(code, "质量数据量纲异常", period=period)
    flags, score = [], 0
    for identifier, rule in cfg["red_flags"].items():
        if "beneish_level" in rule:
            value = m_level
            hit = value == rule["beneish_level"]
            threshold = cfg["beneish"]["high" if value == "HIGH" else "watch"]
        else:
            value = row.get(rule["col"])
            if value is None or (rule.get("requires_positive_roe") and not (row["roe_avg"] is not None and row["roe_avg"] > 0)):
                continue
            threshold = float(rule["val"])
            hit = value < threshold if rule["op"] == "lt" else value > threshold
        if hit:
            flags.append({"id": identifier, "desc": rule.get("desc", identifier),
                          "weight": rule["weight"], "value": value, "threshold": threshold})
            score += float(rule["weight"])
    score = min(score, float(cfg["levels"]["maximum_score"]))
    level = "BLOCK" if score >= float(cfg["levels"]["block"]) else (
        "WATCH" if score >= float(cfg["levels"]["watch"]) else "PASS")
    missing = [key for key in cfg.get("required_quality_fields", []) if row.get(key) is None]
    if cfg.get("require_beneish", True) and m_level not in {"HIGH", "WATCH", "LOW"}:
        missing.append("beneish")
    # Known vetoes remain vetoes even if another field is unavailable.
    if missing and level != "BLOCK":
        level = "NO_DATA"
        flags.append({"id": "incomplete_evidence", "desc": "缺少风险证据：" + ",".join(missing), "weight": 0})
    return {"code": code, "score": score, "level": level, "flags": flags,
            "period": period, "missing": missing}


def _snapshot_day(as_of, cache_dir):
    if as_of is not None:
        return iso_day(as_of)
    db = Path(cache_dir) / "bars.db"
    if db.exists():
        try:
            with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=3) as con:
                value = con.execute("SELECT MAX(date) FROM daily_bar WHERE adjust='qfq'").fetchone()[0]
                if value:
                    return iso_day(value)
        except (sqlite3.Error, ValueError):
            pass
    return date.today().isoformat()


def _beneish_evidence(row, previous, fundamental, cfg):
    """Existing degraded formula, evaluated only with verified known inputs."""
    from risk.beneish import beneish_degraded
    if previous is None:
        return {"level": None, "m_score": None, "mode": "unavailable", "note": "缺少两期可靠公告日质量数据"}
    yoy = _num((fundamental or {}).get("sq_rev_yoy"))
    # This field's configured contract is a fractional growth rate.
    sgi = 1 + yoy if yoy is not None else None
    result = beneish_degraded(_num(row.get("gp_margin")), _num(previous.get("gp_margin")),
                             _num(row.get("liability_to_asset")), _num(previous.get("liability_to_asset")),
                             _num(row.get("cfo_to_np")), sgi, _num(row.get("roe_avg")), config=cfg["beneish"])
    if not result:
        return {"level": None, "m_score": None, "mode": "unavailable", "note": "Beneish关键项缺失"}
    score = result["m_score"]
    result["level"] = "HIGH" if score > float(cfg["beneish"]["high"]) else (
        "WATCH" if score > float(cfg["beneish"]["watch"]) else "LOW")
    result["input_periods"] = [previous["period"], row["period"]]
    result["announcement_dates"] = [previous["ann_date"], row["ann_date"]]
    result["source"] = "verified_pit_quality;degraded_formula"
    required = cfg["beneish"].get("required_components")
    if not isinstance(required, list) or any(result["components"].get(key) is None for key in required):
        result.update(level=None, mode="unavailable", note="Beneish必需分量缺失，不据此宣称低风险")
    return result


def risk_snapshot(codes=None, as_of=None, *, cache_dir=None):
    """Compute one batch without IO side effects; single-security uses this too."""
    root = Path(cache_dir) if cache_dir is not None else CACHE_DIR
    day = _snapshot_day(as_of, root)
    requested = None if codes is None else list(dict.fromkeys(str(c).strip().upper() for c in codes if c))
    try:
        cfg = _settings()
        quality = financial_snapshot("quality", day, cache_dir=root)
        financials = financial_snapshot("fundamentals", day, cache_dir=root)
        version = str(cfg["version"])
        digest = hashlib.sha256(json.dumps(cfg, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        by_code, history = {}, {}
        for row in quality["history"]:
            history.setdefault(row["code"], []).append(row)
        fundamentals = {r["code"]: r for r in financials["rows"]}
        selected = requested if requested is not None else sorted(history)
        for code in selected:
            rows = history.get(code, [])
            evidence = {"code": code, "as_of": day, "model_version": version, "configuration_sha256": digest,
                        "quality": quality["evidence"], "financials": financials["evidence"]}
            if not rows:
                by_code[code] = _no_data(code, "无可靠公告日的质量数据", evidence=evidence)
                continue
            row = rows[-1]
            beneish = _beneish_evidence(row, rows[-2] if len(rows) > 1 else None, fundamentals.get(code), cfg)
            result = _check_row(code, row["period"], *(row.get(k) for k in
                ("roe_avg", "gp_margin", "current_ratio", "liability_to_asset", "cfo_to_np")),
                m_level=beneish.get("level"), config=cfg)
            evidence.update(period=row["period"], ann_date=row["ann_date"], source=row["source"],
                            beneish=beneish, status="unavailable" if result["level"] == "NO_DATA" else "available")
            result.update(evidence=evidence, beneish=beneish)
            by_code[code] = result
        return {"date": day, "version": version, "by_code": by_code,
                "evidence": {"quality": quality["evidence"], "financials": financials["evidence"],
                             "configuration_sha256": digest}}
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
        reason = "风险计算不可用：" + str(exc)
        return {"date": day, "version": None,
                "by_code": {c: _no_data(c, reason, evidence={"as_of": day, "status": "unavailable", "reason": reason}) for c in requested or []},
                "evidence": {"status": "unavailable", "reason": reason}}


def check_one(code, as_of=None, *, cache_dir=None):
    code = str(code).strip().upper()
    return risk_snapshot([code], as_of, cache_dir=cache_dir)["by_code"][code]


def scan_all(limit=None, as_of=None, *, persist=True, cache_dir=None):
    """Compatibility report writer. Use risk_snapshot for read-only consumers."""
    snapshot = risk_snapshot(as_of=as_of, cache_dir=cache_dir)
    results = sorted(snapshot["by_code"].values(), key=lambda r: -(r.get("score") or 0))
    if limit:
        results = results[:limit]
    stats = {"total": len(results), **{level: sum(r["level"] == level for r in results)
                                      for level in ("PASS", "WATCH", "BLOCK", "NO_DATA")}}
    output = {"date": snapshot["date"], "version": snapshot["version"],
              "stats": stats, "results": results, "evidence": snapshot["evidence"]}
    if persist:
        from data.pipeline_runtime import atomic_json
        OUT.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(OUT.parent / f"stock_risk_map_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.json", output)
        atomic_json(OUT, output)
    return output


def risk_level(code, as_of=None):
    result = check_one(code, as_of)
    return "WATCH" if result["level"] == "NO_DATA" else result["level"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--code")
    parser.add_argument("--scan", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--date")
    args = parser.parse_args()
    if args.code:
        print(json.dumps(check_one(args.code, args.date), ensure_ascii=False, indent=1))
    elif args.scan:
        print(json.dumps(scan_all(as_of=args.date)["stats"], ensure_ascii=False))
    elif args.status:
        snapshot = risk_snapshot(as_of=args.date)
        print(json.dumps({"date": snapshot["date"], "n": len(snapshot["by_code"]), "evidence": snapshot["evidence"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
