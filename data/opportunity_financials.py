# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Read-only, announcement-date financial snapshots for opportunities and risk.

Report periods and legacy ``pub_date`` values are never invented as announcement
dates. Missing schemas, unverified dates and conflicting versions are evidence of
missing data, not zero-valued financial factors.
"""
from datetime import date, datetime
import math
from pathlib import Path
import re
import sqlite3

from data.config import load_config, resolve_cache_dir


def iso_day(value):
    text = str(value or "").strip()
    if re.fullmatch(r"\d{8}", text):
        text = datetime.strptime(text, "%Y%m%d").date().isoformat()
    return date.fromisoformat(text).isoformat()


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
        raise ValueError("Invalid financial schema identifier")
    return '"' + value + '"'


def _number(value):
    try:
        result = float(value) if not isinstance(value, bool) else float("nan")
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def financial_snapshot(kind, as_of=None, *, cache_dir=None, config=None):
    """Return latest known version per security/period plus availability evidence.

    Sources are ordered by preference. Missing financial fields stay ``None``.
    Coverage is counted after filtering real announcement dates at ``as_of``.
    No SQLite connection in this module can create or change a database.
    """
    day = iso_day(as_of or date.today().isoformat())
    cfg = config if config is not None else load_config("opportunities", strict=True)
    spec = (cfg.get("financials") or {}).get(kind) or {}
    minimum = int(spec.get("minimum_period_coverage", 1))
    if minimum < 1:
        raise ValueError("Financial coverage minimum must be positive")
    root = Path(cache_dir) if cache_dir is not None else resolve_cache_dir()
    evidence = {"as_of": day, "kind": kind, "sources": [], "rejected": {},
                "limitations": ["无可靠公告日的数据不进入时点因子；缺失值不补零"]}
    combined, conflicted = {}, set()
    for source in spec.get("sources") or []:
        source_evidence = {"source": source.get("id"), "rows": 0, "status": "unavailable"}
        evidence["sources"].append(source_evidence)
        try:
            db = root / str(source["database"])
            if not db.is_file():
                source_evidence["reason"] = "数据库缺失"
                continue
            table = source["table"]
            code_col = source.get("code_column", "code")
            period_col = source.get("period_column", "period")
            ann_col = source.get("announcement_column", "ann_date")
            # pub_date is a mixed-source legacy field in this project. It cannot
            # be upgraded to PIT merely by a YAML alias or a calendar lag.
            if ann_col == "pub_date":
                raise ValueError("混源pub_date不能作为可靠公告日期")
            fields = source.get("fields") or {}
            with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True,
                                 timeout=float(cfg.get("read_timeout_s", 3))) as con:
                columns = {r[1] for r in con.execute("PRAGMA table_info(" + _identifier(table) + ")")}
                required = {code_col, period_col, ann_col}
                if not required <= columns:
                    source_evidence["reason"] = "缺少可靠公告日或证券/报告期字段"
                    continue
                selected = [code_col, period_col, ann_col]
                available = {key: column for key, column in fields.items() if column in columns}
                if not available:
                    source_evidence["reason"] = "无可用财务字段"
                    continue
                selected.extend(dict.fromkeys(available.values()))
                raw_rows = con.execute("SELECT " + ",".join(map(_identifier, selected))
                                       + " FROM " + _identifier(table)).fetchall()
            records, duplicate_values = [], {}
            for raw in raw_rows:
                raw = dict(zip(selected, raw))
                try:
                    period, announced = iso_day(raw[period_col]), iso_day(raw[ann_col])
                    if not period < announced <= day:
                        raise ValueError("not known at snapshot")
                    code = str(raw[code_col] or "").strip().upper()
                    if not code:
                        raise ValueError("missing code")
                except (ValueError, TypeError):
                    evidence["rejected"]["invalid_or_unavailable_date"] = evidence["rejected"].get("invalid_or_unavailable_date", 0) + 1
                    continue
                values = {key: _number(raw.get(column)) for key, column in fields.items()}
                record = {"code": code, "period": period, "ann_date": announced,
                          "source": source["id"], **values}
                key = (code, period, announced)
                if key in duplicate_values and duplicate_values[key] != values:
                    conflicted.add(code)
                    evidence["rejected"]["conflicting_versions"] = evidence["rejected"].get("conflicting_versions", 0) + 1
                duplicate_values[key] = values
                records.append(record)
            # Source preference is preserved; revisions within the same source
            # are selected by actual announcement date, never file mtime.
            for record in sorted(records, key=lambda r: r["ann_date"], reverse=True):
                combined.setdefault((record["code"], record["period"]), record)
            source_evidence.update(status="read", rows=len(records))
        except (OSError, sqlite3.Error, KeyError, TypeError, ValueError) as exc:
            source_evidence["reason"] = str(exc)
    counts = {}
    for (code, period), row in combined.items():
        if code not in conflicted and any(_number(v) is not None for k, v in row.items()
                                           if k not in {"code", "period", "ann_date", "source"}):
            counts[period] = counts.get(period, 0) + 1
    eligible = {period for period, count in counts.items() if count >= minimum}
    history = [row for (code, period), row in combined.items()
               if period in eligible and code not in conflicted]
    history.sort(key=lambda row: (row["code"], row["period"], row["ann_date"]))
    latest = {}
    for row in history:
        latest[row["code"]] = row
    evidence.update(period_coverage=counts, minimum_period_coverage=minimum,
                    eligible_periods=sorted(eligible), securities=len(latest),
                    status="available" if latest else "unavailable")
    return {"as_of": day, "rows": list(latest.values()), "history": history, "evidence": evidence}
