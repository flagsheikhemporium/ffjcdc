# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""腾讯公开日线，独立下载，不填补停牌日，不直接写数据库。

字段定义参照 AkShare stock_zh_a_hist_tx；本项目保留换手率百分数，
普通A股成交量由手转股，科创板使用股。未知历史ST保持空值。
"""
import json
import re
import shutil
import subprocess
from datetime import date, datetime, timedelta

import pandas as pd

from data.config import load_config


def fetch_daily(code, start, end=None, adjust="qfq", timeout=12):
    code = str(code).strip().upper()
    if not re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", code):
        raise ValueError("腾讯日线需要带市场的六位A股代码")
    if adjust not in ("qfq", "hfq", "none"):
        raise ValueError("未知复权口径")
    start_day = datetime.strptime(str(start).replace("-", ""), "%Y%m%d").date()
    end_day = datetime.strptime(str(end or date.today()).replace("-", ""), "%Y%m%d").date()
    if start_day > end_day:
        raise ValueError("行情起点晚于终点")
    cfg = load_config("daily_sources", strict=True)["sources"]["tencent"]
    executable = shutil.which("curl")
    if not executable:
        raise RuntimeError("腾讯HTTP适配需要curl客户端")
    symbol = code[-2:].lower() + code[:6]
    flag = "" if adjust == "none" else adjust
    # 每个请求最多640个交易日。按年请求并去重，不把最新640日误当完整历史。
    rows = []
    for year in range(start_day.year, end_day.year + 1):
        left = date(year, 1, 1) - timedelta(days=10)
        right = min(end_day, date(year, 12, 31))
        url = f"{cfg['endpoint']}?param={symbol},day,{left},{right},640,{flag}"
        result = subprocess.run([executable, "--noproxy", "*", "--fail", "--silent", "--show-error",
                                 "--max-time", str(timeout), url], capture_output=True,
                                timeout=float(timeout) + 2, check=False)
        if result.returncode:
            raise ConnectionError(f"腾讯日线网络失败(curl {result.returncode})")
        payload = json.loads(result.stdout)
        if payload.get("code") != 0:
            raise ValueError(f"腾讯日线错误: {payload.get('msg', '')}")
        entry = (payload.get("data") or {}).get(symbol) or {}
        # 没有复权事件时接口可能返回day；有复权key时优先使用请求口径。
        values = entry.get(flag + "day") if flag else entry.get("day")
        if values is None:
            values = entry.get("day", [])
        for row in values:
            if len(row) < 9:
                raise ValueError("腾讯日线字段不完整")
            rows.append([row[0], row[1], row[3], row[4], row[2], row[5], row[8], row[7]])
    frame = pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume", "amount", "turn"])
    if frame.empty:
        return frame
    frame["date"] = pd.to_datetime(frame["date"], errors="raise").dt.strftime("%Y-%m-%d")
    frame = frame.sort_values("date").drop_duplicates("date", keep="last").reset_index(drop=True)
    for column in ("open", "high", "low", "close", "volume", "amount", "turn"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    units = cfg["native_unit_multipliers"]
    multiplier = float(units["volume_default"])
    for prefix, value in units.get("volume_prefixes", {}).items():
        if symbol.startswith(prefix):
            multiplier = float(value)
            break
    frame["volume"] *= multiplier
    frame["amount"] *= float(units["amount"])
    frame["preclose"] = frame.close.shift(1)
    frame["pct_chg"] = (frame.close / frame.preclose - 1) * 100
    frame["is_st"] = None
    frame["code"] = code
    return frame[(frame.date >= start_day.isoformat()) & (frame.date <= end_day.isoformat())].reset_index(drop=True)
