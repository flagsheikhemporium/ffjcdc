# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Isolated provider reader. No database or artifact writes, no global timeouts."""
import contextlib
import json
import math
import re
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo


def _source_timestamp(value, now):
    """Provider dates remain distinct from the local observation clock."""
    if value is None:
        return None
    text = str(value).strip()
    local = ZoneInfo("Asia/Shanghai")
    try:
        if re.fullmatch(r"\d{10}(\.\d+)?", text):
            return datetime.fromtimestamp(float(text), timezone.utc)
        if re.fullmatch(r"\d{13}", text):
            return datetime.fromtimestamp(float(text) / 1000, timezone.utc)
        # A time of day alone does not prove which trading day it belongs to.
        if re.fullmatch(r"\d{6}|\d{2}:\d{2}(:\d{2})?", text):
            return None
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=local) if parsed.tzinfo is None else parsed
    except (ValueError, OverflowError, OSError):
        return None


def snapshot(df, cfg):
    import pandas as pd
    if df is None or df.empty:
        raise ValueError("空快照")
    for key in ("代码", "名称", "最新价", "涨跌幅", "成交额"):
        if key not in df:
            raise ValueError("行情缺少列: " + key)
    price = pd.to_numeric(df["最新价"], errors="coerce")
    change = pd.to_numeric(df["涨跌幅"], errors="coerce")
    amount = pd.to_numeric(df["成交额"], errors="coerce")
    now = datetime.now(timezone.utc)
    observed = now.isoformat()
    quotes, timestamps, provided_times = {}, [], []
    for index in range(len(df)):
        code = str(df["代码"].iloc[index]).strip().lower()
        if re.fullmatch(r"(sh|sz|bj)\d{6}", code) and math.isfinite(price.iloc[index]) and price.iloc[index] > 0:
            source_time = next((str(df[col].iloc[index]) for col in ("时间", "时间戳", "更新时间")
                                if col in df and pd.notna(df[col].iloc[index])), None)
            asof = _source_timestamp(source_time, now)
            source_age = (now - asof).total_seconds() if asof else None
            quote_stale = (source_age is None or source_age > float(cfg["max_snapshot_age_seconds"])
                           or source_age < -float(cfg["future_tolerance_seconds"]))
            if asof is not None:
                timestamps.append(asof)
            if source_time is not None:
                provided_times.append(source_time)
            quotes[code[2:] + "." + code[:2].upper()] = {
                "price": round(float(price.iloc[index]), 3),
                "pct": round(float(change.iloc[index]), 2) if math.isfinite(change.iloc[index]) else None,
                "price_asof": asof.isoformat() if asof else None, "observed_at": observed,
                "stale": quote_stale}
    if not quotes:
        raise ValueError("快照无有效价格")
    asof = max(timestamps) if timestamps else None
    source_time = asof.isoformat() if asof else None
    source_age = (now - asof).total_seconds() if asof else None
    unverified_time = bool(provided_times) and asof is None
    stale = all(quote["stale"] for quote in quotes.values())
    def leaders(indices):
        return [{"code": str(df.loc[i, "代码"]), "name": str(df.loc[i, "名称"]), "pct": float(change.loc[i])}
                for i in indices]
    count = int(cfg["leaders"])
    finite_change = change.where(change.abs() < float("inf")).dropna()
    finite_amount = amount.where(amount.abs() < float("inf")).dropna()
    result = {"ok": True, "source": "sina_realtime", "fetched_at": observed,
            "ts": datetime.now().strftime("%H:%M:%S"), "snap_time": source_time,
            "stale": stale, "source_age_seconds": source_age,
            "timestamp_basis": "provider" if asof else ("unverified_provider" if unverified_time else "observed_only"),
            "n_stocks": len(df), "partial": len(df) < int(cfg["minimum_sample"]),
            "up": int((change > 0).sum()), "down": int((change < 0).sum()), "flat": int((change == 0).sum()),
            "limit_up": int((change >= float(cfg["near_limit_pct"])).sum()),
            "limit_down": int((change <= -float(cfg["near_limit_pct"])).sum()),
            "median_chg": round(float(finite_change.median()), 2) if len(finite_change) else None,
            "total_amount_yi": round(float(finite_amount.sum()) / 1e8, 0),
            "gainers": leaders(finite_change.nlargest(count).index),
            "losers": leaders(finite_change.nsmallest(count).index), "quotes": quotes}
    if stale:
        result["error"] = "数据源快照时间超出实时有效范围，禁止用于实时估值"
    return result


def main():
    # Provider progress output must never corrupt the machine-readable payload.
    with contextlib.redirect_stdout(sys.stderr):
        import akshare
        from deck.services.market import _realtime_settings
        result = snapshot(akshare.stock_zh_a_spot(), _realtime_settings())
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
