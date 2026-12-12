"""One explicit snapshot contract, composed from existing read services.

Missing/invalid/partial inputs retain their provenance and never become empty
holdings or candidate counts. Configuration owns the displayed section catalog.
"""
from datetime import datetime, timezone
from pathlib import Path

from data.config import load_config

BASE = Path(__file__).resolve().parents[2]


def _path_value(data, path):
    for key in path.split("."):
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def _artifact(pattern, directory, fallback):
    from deck.services.artifacts import read_source
    path, result = read_source(BASE, pattern, directory, fixed=fallback)
    data = result["data"]
    if not isinstance(data, dict):
        data = {}
    return {**data, "_meta": {"available": result["meta"]["available"],
                              "status": result["meta"]["status"], "stale": result["meta"]["stale"],
                              "sources": {str(path): result["meta"]}}}


def _providers():
    from deck import live_api
    return {"pitch": lambda: _artifact("pitch_v2*.json", "logs", "pitch_v2.json"),
            "regime": lambda: _artifact("dynamic_regime*.json", "output", "dynamic_regime.json"),
            "pool": lambda: _artifact("opp_pool_*.json", "logs", "opportunity_pool.json"),
            "holdings": live_api.live_holdings, "strong_hits": live_api.live_strong_hits,
            "turnlow": live_api.live_turnlow_top}


def _section(spec, read):
    source = spec["source"]
    item = {"key": spec["key"], "label": spec["label"], "source": source,
            "data_date": None, "available": False, "availability": "unavailable", "stale": False}
    try:
        payload = read()
        if not isinstance(payload, dict):
            raise ValueError("来源未返回对象")
        meta = payload.get("_meta") or {}
        sources = meta.get("sources") or {}
        dates = {s.get("data_date") for s in sources.values() if isinstance(s, dict) and s.get("data_date")}
        item["data_date"] = payload.get("data_date") or payload.get("date") or (next(iter(dates)) if len(dates) == 1 else None)
        item["sources"] = sources
        item["stale"] = bool(payload.get("stale") or meta.get("stale"))
        if not payload or payload.get("ok") is False or payload.get("error") or meta.get("available") is False:
            raise ValueError(payload.get("error") or "来源不可用")
        paths = spec.get("collections") or ([spec["collection"]] if spec.get("collection") else [])
        values = payload
        if paths:
            values = next((value for path in paths if isinstance(value := _path_value(payload, path), list)), None)
            if values is None:
                raise ValueError("来源缺少列表字段；数量未知")
            item["count"] = len(values)
            rows = values[:int(spec["limit"])]
        else:
            values = payload.get("timing") if isinstance(payload.get("timing"), dict) else payload
            if not any(_path_value(values, field["key"]) is not None for field in spec.get("fields", [])):
                raise ValueError("来源缺少快照字段")
            rows = [values]
        item["rows"] = [" · ".join(field["label"] + ": " + str(value if (value := _path_value(row, field["key"])) is not None else "—")
                                   for field in spec.get("fields", [])) for row in rows if isinstance(row, dict)]
        item["available"] = True
        item["availability"] = "partial" if meta.get("status") == "partial" or item["stale"] else "available"
        item["errors"] = meta.get("errors") or []
    except Exception as exc:
        item["error"] = str(exc)[:300]
    return item


def snapshot(providers=None, config=None):
    cfg = config if config is not None else load_config("control_snapshot", strict=True)
    readers = providers if providers is not None else _providers()
    sections = []
    for spec in cfg.get("sections") or []:
        if not isinstance(spec, dict):
            continue
        def read(spec=spec):
            provider = readers.get(spec.get("provider"))
            if provider is None:
                raise ValueError("快照提供方未注册")
            return provider()
        sections.append(_section(spec, read))
    available = any(s["available"] for s in sections)
    complete = bool(sections) and all(s["availability"] == "available" for s in sections)
    dates = sorted({s["data_date"] for s in sections if s["data_date"]})
    lines = ["【量化来源快照】", "快照仅汇总原始来源；缺失数据不表示零持仓或零候选。"]
    for section in sections:
        count = " · " + str(section["count"]) + " 条" if "count" in section else ""
        lines.append("【" + section["label"] + "】" + section["availability"] + count +
                     " · source=" + section["source"] + " · data_date=" + str(section["data_date"] or "未知"))
        lines.extend(section.get("rows") or [])
        if section.get("error"):
            lines.append("不可用: " + section["error"])
    status = "available" if complete else "partial" if available else "unavailable"
    return {"ok": True, "availability": status, "data_date": dates[0] if len(dates) == 1 else None,
            "data_dates": dates, "generated_at": datetime.now(timezone.utc).isoformat(),
            "session_filters": cfg.get("session_filters") or {},
            "sections": sections, "text": "\n".join(lines),
            "_meta": {"available": available, "status": status, "stale": not complete,
                      "sources": {s["key"]: {k: s.get(k) for k in ("source", "data_date", "available", "availability", "stale", "error")} for s in sections}}}
