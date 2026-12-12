# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""One configured month effect for both signal scoring and API presentation."""
from datetime import date, datetime
import math

from data.config import load_config


def month_effect(as_of=None):
    day = date.fromisoformat(str(as_of)[:10]) if as_of else datetime.now().date()
    cfg = load_config("calendar_scoring", strict=True)
    item = (cfg.get("months") or {}).get(str(day.month))
    if item is None:
        item = (cfg.get("months") or {}).get(day.month, {})
    if not isinstance(item, dict):
        raise ValueError("月份评分配置必须为对象")
    bonus = float(item.get("bonus", 0))
    if not math.isfinite(bonus):
        raise ValueError("月份评分必须为有限值")
    return {"month": day.month, "bonus": bonus,
            "label": str(item.get("label") or ""), "note": str(item.get("note") or cfg.get("neutral_note") or ""),
            "rule_version": cfg.get("version"), "as_of": day.isoformat()}
