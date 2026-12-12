# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""配置驱动的日历窗口；同一登记表供简报提示与扫描评分读取。

日期、分数与证据统一维护于 config/calendar_windows.yaml（缺省读模板）。
每次调用重新读取；未登记的年份没有窗口，坏配置不产生加分。
"""
import logging
import math
from datetime import datetime

from data.config import ConfigError, load_config

_LOG = logging.getLogger(__name__)


def _date(value=None):
    if value is None:
        return datetime.now().date()
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _windows():
    try:
        config = load_config("calendar_windows", strict=True)
    except (ConfigError, OSError):
        _LOG.warning("Calendar window configuration unavailable; no active windows")
        return []
    rows = config.get("windows")
    if not isinstance(rows, list):
        return []
    result = []
    for row in rows:
        if not isinstance(row, dict) or row.get("enabled", True) is not True:
            continue
        start, end = _date(row.get("start", "")), _date(row.get("end", ""))
        bonus = row.get("bonus")
        if (not isinstance(row.get("id"), str) or not row["id"].strip() or
                not isinstance(row.get("label"), str) or not row["label"].strip() or
                not start or not end or end < start or
                isinstance(bonus, bool) or not isinstance(bonus, (int, float)) or not math.isfinite(bonus) or
                not isinstance(row.get("evidence", ""), str)):
            continue
        result.append({"window": row["id"], "label": row["label"], "start": start,
                       "end": end, "bonus": bonus, "evidence": row.get("evidence", "")})
    return result


def get_window(d: str = None) -> dict | None:
    """输入YYYY-MM-DD（默认今天）；边界含首尾，跨年窗口同样有效。

    返回结构保持 {window,label,start,end,bonus,evidence,days_left}。
    """
    day = _date(d)
    if day is None:
        return None
    for window in _windows():
        if window["start"] <= day <= window["end"]:
            return dict(window, start=window["start"].isoformat(), end=window["end"].isoformat(),
                        days_left=(window["end"] - day).days)
    return None


def upcoming(d: str = None, horizon_days: int = 14) -> list:
    """未来horizon_days自然日内将进入的窗口；当天已开始的窗口不算未来。"""
    day = _date(d)
    if day is None or isinstance(horizon_days, bool) or not isinstance(horizon_days, int) or horizon_days < 0:
        return []
    out = []
    for window in _windows():
        days_to = (window["start"] - day).days
        if 0 < days_to <= horizon_days:
            out.append({"window": window["window"], "label": window["label"],
                        "start": window["start"].isoformat(), "bonus": window["bonus"],
                        "days_to": days_to, "evidence": window["evidence"]})
    return sorted(out, key=lambda window: window["days_to"])


if __name__ == "__main__":
    import sys
    d = sys.argv[1] if len(sys.argv) > 1 else None
    print("当前窗口:", get_window(d) or "无（正常市场）")
    print("未来预告:", upcoming(d))
