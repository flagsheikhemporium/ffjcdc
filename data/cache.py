# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""本地缓存唯一读取接口（M1 数据管道 · 基础版）

架构要求（主文档 4.5③）：网络数据（无论哪个源）只负责写入本地 SQLite/Parquet，
策略/回测**只读本地库** —— 断网、断源都不影响已缓存数据。

本轮实现（SQLite 日线缓存 · 单库）：
- `daily_bar` 表：按 (code, date, adjust) 主键 upsert，多源双写安全
- `bar_meta` 表：每只股票缓存覆盖范围（增量更新 / 覆盖率判断）

★单库化（2026-09）：移除 2026-08-10 因「环境写保护锁」引入的双库/时间戳库/写路由绕行。
  - 唯一读写目标 = bars.db；不再有 bars_incr.db / bars_incr_*.db。
  - 不可写时由 SQLite 抛 OperationalError（明确暴露权限/锁问题），不再静默路由到临时库。

统一代码格式：'600519.SH' / '000001.SZ'
adjust：'qfq' 前复权 / 'hfq' 后复权 / 'none' 不复权
"""
import os
import sqlite3
import time
from pathlib import Path

import pandas as pd

from data.config import load_params, resolve_cache_dir

# Backward-compatible name; launcher and cache clients share the resolver.
_resolve_cache_dir = resolve_cache_dir

CACHE_DIR = _resolve_cache_dir()
DEFAULT_DB = CACHE_DIR / "bars.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS daily_bar (
    code       TEXT NOT NULL,
    date       TEXT NOT NULL,
    open       REAL, high REAL, low REAL, close REAL,
    preclose   REAL, volume REAL, amount REAL,
    turn       REAL, pct_chg REAL, is_st INTEGER,
    adjust     TEXT NOT NULL,
    source     TEXT NOT NULL,
    PRIMARY KEY (code, date, adjust)
);
CREATE INDEX IF NOT EXISTS idx_daily_bar ON daily_bar (code, adjust, date);
CREATE INDEX IF NOT EXISTS idx_daily_bar_adjust_date_code ON daily_bar (adjust, date, code);

CREATE TABLE IF NOT EXISTS bar_meta (
    code       TEXT NOT NULL,
    adjust     TEXT NOT NULL,
    start_date TEXT,
    end_date   TEXT,
    rows       INTEGER,
    updated_at TEXT,
    PRIMARY KEY (code, adjust)
);
"""

_NUM_COLS = ["open", "high", "low", "close", "preclose",
             "volume", "amount", "turn", "pct_chg"]


# ★2026-08-15 单位归一（统一标准，消除混源 bug 根因）
#   bars.db 混源：tushare/tushare_backup = amount千元、volume手；baostock/akshare = amount元、volume股
#   消费端凡用 amount/volume 参与计算（换手率/PB/成交额占比等），必须先经本函数归一，禁止各写各的 ×1000。
def normalize_units(df: pd.DataFrame) -> pd.DataFrame:
    """把混源 amount/volume 归一为统一单位：amount=元、volume=股。
    按 source 列判断：tushare/tushare_backup（千元/手）→ amount×1000、volume×100；
    baostock/akshare（元/股）不变。无 source 列时保守不转换（调用方需自证单位）。"""
    if df is None or df.empty or "source" not in df.columns:
        return df
    ts = df["source"].isin(["tushare", "tushare_backup"])
    if ts.any():
        df = df.copy()
        if "amount" in df.columns:
            df.loc[ts, "amount"] = pd.to_numeric(df.loc[ts, "amount"], errors="coerce") * 1000.0
        if "volume" in df.columns:
            df.loc[ts, "volume"] = pd.to_numeric(df.loc[ts, "volume"], errors="coerce") * 100.0
    return df


class DailyCache:
    """SQLite 日线缓存：唯一读取接口（策略/回测只允许经它取数）。

    ★单库：唯一读写目标 = bars.db（db_path 参数显式指定时用于测试/特殊用途）。
    """

    # ★#347 最新交易日缓存（模块级）——latest_trade_date 每调一次 COUNT 全表扫 2.5s，
    #   门户 live_chain/_minute_node 每轮多调导致冷启动 6s；最新交易日每天只变一次，缓存安全
    _LTD_CACHE = {"ts": 0.0, "val": None, "ver": None}

    def __init__(self, db_path=None, read_only=False):
        self.db_path = Path(db_path) if db_path else DEFAULT_DB
        self.read_only = bool(read_only)
        if self.read_only:
            if not self.db_path.is_file():
                raise FileNotFoundError("只读行情库不存在: " + str(self.db_path))
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._init_schema()

    # ---------- 内部 ----------
    def _conn(self):
        if self.read_only:
            try:
                timeout = max(0.0, float((load_params().get('data') or {}).get('sqlite_read_timeout_s', 60)))
            except (TypeError, ValueError):
                timeout = 60.0
            con = sqlite3.connect(self.db_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=timeout)
            con.execute('PRAGMA query_only=ON')
            return con
        try:
            timeout = float((load_params().get('data') or {}).get('sqlite_write_timeout_s', 60))
            if not 0 <= timeout <= 300:
                raise ValueError('write timeout out of range')
        except (TypeError, ValueError):
            timeout = 60.0
        return sqlite3.connect(self.db_path, timeout=timeout)

    def _init_schema(self):
        with self._conn() as con:
            con.executescript(_SCHEMA)

    @staticmethod
    def _refresh_meta(con, codes, adjust):
        """Recompute touched symbols from actual rows in the writer's transaction."""
        codes = sorted(set(codes))
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        # Technical SQLite bind limit, shared with get_daily_batch's chunks.
        for offset in range(0, len(codes), 500):
            chunk = codes[offset:offset + 500]
            placeholders = ",".join("?" for _ in chunk)
            actual = con.execute(
                "SELECT code,adjust,MIN(date),MAX(date),COUNT(*),? FROM daily_bar "
                f"WHERE adjust=? AND code IN ({placeholders}) GROUP BY code,adjust",
                [stamp, adjust, *chunk]).fetchall()
            con.executemany(
                "INSERT INTO bar_meta(code,adjust,start_date,end_date,rows,updated_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(code,adjust) DO UPDATE SET start_date=excluded.start_date,"
                "end_date=excluded.end_date,rows=excluded.rows,updated_at=excluded.updated_at", actual)

    # ---------- 写入（单库）----------
    def put_daily(self, code, df, adjust="qfq", source="baostock"):
        """写入/合并日线（按主键 upsert）。df 需含标准列：date,open,high,low,close,preclose,volume,amount,turn,pct_chg,is_st"""
        if self.read_only:
            raise PermissionError("只读缓存禁止写入")
        if df is None or df.empty:
            return 0
        code = code.upper()
        rows = []
        for _, r in df.iterrows():
            rows.append((
                code, r["date"],
                _f(r.get("open")), _f(r.get("high")), _f(r.get("low")), _f(r.get("close")),
                _f(r.get("preclose")), _f(r.get("volume")), _f(r.get("amount")),
                _f(r.get("turn")), _f(r.get("pct_chg")), _st_value(r.get("is_st")),
                adjust, source,
            ))
        con = self._conn()
        try:
            con.executemany(
                "INSERT OR REPLACE INTO daily_bar "
                "(code,date,open,high,low,close,preclose,volume,amount,turn,pct_chg,is_st,adjust,source) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            self._refresh_meta(con, [code], adjust)
            con.commit()
        finally:
            con.close()
        return len(rows)

    def put_daily_batch(self, df, adjust="qfq", source="tushare"):
        """★全市场批量写入（Tushare 日线增量用）：df 需含标准列 + code 列，一次 executemany 写入。"""
        if self.read_only:
            raise PermissionError("只读缓存禁止写入")
        if df is None or df.empty:
            return 0
        if "code" not in df.columns:
            raise ValueError("put_daily_batch 需要 df 含 code 列")
        rows = []
        for _, r in df.iterrows():
            rows.append((
                str(r["code"]).upper(), r["date"],
                _f(r.get("open")), _f(r.get("high")), _f(r.get("low")), _f(r.get("close")),
                _f(r.get("preclose")), _f(r.get("volume")), _f(r.get("amount")),
                _f(r.get("turn")), _f(r.get("pct_chg")), _st_value(r.get("is_st")),
                adjust, source,
            ))
        con = self._conn()
        try:
            con.executemany(
                "INSERT OR REPLACE INTO daily_bar "
                "(code,date,open,high,low,close,preclose,volume,amount,turn,pct_chg,is_st,adjust,source) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            self._refresh_meta(con, [row[0] for row in rows], adjust)
            con.commit()
        finally:
            con.close()
        return len(rows)

    # ---------- 读取（唯一读取入口，单库）----------
    def latest_trade_date(self):
        """缓存中最新交易日（任意股票），无数据返回 None。
        ★完整性门槛：该日股票数 <4000（残缺占位）视为无效，回退最近一个 ≥4000 只的完整日。
        ★#358 版本缓存：按 bars.db mtime 版本键缓存——数据没变就永久命中。"""
        _c = DailyCache._LTD_CACHE
        _now = time.time()
        try:
            minimum = max(1, int(load_params().get("data", {}).get("minimum_daily_coverage", 4000)))
        except (TypeError, ValueError):
            minimum = 4000
        try:
            stat = self.db_path.stat()
            wal = Path(str(self.db_path) + "-wal")
            _ver = (str(self.db_path.resolve()), stat.st_mtime_ns, stat.st_size,
                    wal.stat().st_mtime_ns if wal.exists() else None, minimum)
        except Exception:
            _ver = None
        if _c["val"] is not None and _c.get("ver") == _ver:
            return _c["val"]
        if not self.db_path.exists():
            return None
        con = self._conn()
        try:
            row = con.execute(
                "SELECT MAX(date) FROM daily_bar WHERE adjust='qfq' AND code NOT LIKE 'sh.%' AND code NOT LIKE 'sz.%'"
            ).fetchone()
            best = row[0] if row and row[0] else None
            # 与新鲜度门控使用相同的配置门槛，仅统计前复权日线。
            full = con.execute(
                "SELECT date FROM daily_bar WHERE adjust='qfq' AND code NOT LIKE 'sh.%' AND code NOT LIKE 'sz.%' "
                "GROUP BY date HAVING COUNT(DISTINCT code) >= ? ORDER BY date DESC LIMIT 1", (minimum,)
            ).fetchone()
        finally:
            con.close()
        val = (full[0] if full and full[0] else best)
        _c["ts"] = _now
        _c["val"] = val
        _c["ver"] = _ver
        return val

    def get_daily(self, code, start=None, end=None, adjust="qfq"):
        """按 code+adjust 读取日线，可选区间过滤，按日期升序。无数据返回 None"""
        code = code.upper()
        if not self.db_path.exists():
            return None
        sql = ("SELECT code,date,open,high,low,close,preclose,volume,amount,"
               "turn,pct_chg,is_st,adjust,source FROM daily_bar "
               "WHERE code=? AND adjust=?")
        args = [code, adjust]
        if start:
            sql += " AND date>=?"
            args.append(start)
        if end:
            sql += " AND date<=?"
            args.append(end)
        sql += " ORDER BY date"
        con = self._conn()
        try:
            cur = con.execute(sql, args)
            cols = [d[0] for d in cur.description]
            rows = cur.fetchall()
        finally:
            con.close()
        if not rows:
            return None
        df = pd.DataFrame(rows, columns=cols)
        for c in _NUM_COLS:
            df[c] = pd.to_numeric(df[c], errors="coerce")
        return df

    def get_daily_batch(self, codes, start=None, end=None, adjust="qfq", fields=None):
        """★批量读取：一次 SQL 全拉（分块 ≤500 只/批，绕 SQLite 变量上限 999）。
        返回 {code.upper(): DataFrame(按日期升序)}；无数据的 code 不在字典。
        ★fields 裁剪：默认 None=全列；传 fields=["close"] 等只取所需列。"""
        codes = [str(c).upper() for c in codes if c]
        if not codes:
            return {}
        if fields is None:
            sel_cols = ["code", "date", "open", "high", "low", "close", "preclose",
                        "volume", "amount", "turn", "pct_chg", "is_st", "adjust", "source"]
            num_cols = list(_NUM_COLS)
        else:
            flds = [f for f in fields if f in _NUM_COLS or f == "is_st"]
            sel_cols = ["code", "date"] + flds + ["adjust"]
            num_cols = [f for f in flds if f in _NUM_COLS]
        if not self.db_path.exists():
            return {}
        sql_head = ("SELECT " + ",".join(sel_cols) +
                    " FROM daily_bar WHERE adjust=? AND code IN (")
        out_all = {}   # code -> DataFrame
        con = self._conn()
        try:
            for i in range(0, len(codes), 500):
                chunk = codes[i:i + 500]
                sql = sql_head + ",".join("?" * len(chunk)) + ")"
                args = [adjust] + list(chunk)
                if start:
                    sql += " AND date>=?"
                    args.append(start)
                if end:
                    sql += " AND date<=?"
                    args.append(end)
                cur = con.execute(sql, args)
                cols = [d[0] for d in cur.description]
                rows = cur.fetchall()
                if not rows:
                    continue
                df = pd.DataFrame(rows, columns=cols)
                for c in num_cols:
                    df[c] = pd.to_numeric(df[c], errors="coerce")
                for code, g in df.groupby("code"):
                    out_all[code] = g
        finally:
            con.close()
        return {code: df.sort_values("date").reset_index(drop=True)
                for code, df in out_all.items()}

    def get_meta(self, code, adjust="qfq"):
        """Verify legacy metadata against actual bars without mutating read paths."""
        code = code.upper()
        if not self.db_path.exists():
            return None
        con = self._conn()
        try:
            try:
                cur = con.execute(
                    "SELECT code,adjust,start_date,end_date,rows,updated_at "
                    "FROM bar_meta WHERE code=? AND adjust=?", (code, adjust))
                row = cur.fetchone()
            except sqlite3.OperationalError as exc:
                if "no such table: bar_meta" not in str(exc):
                    raise
                row = None
            actual = con.execute(
                "SELECT MIN(date),MAX(date),COUNT(*) FROM daily_bar WHERE code=? AND adjust=?",
                (code, adjust)).fetchone()
        finally:
            con.close()
        if not actual or not actual[2]:
            return None
        current = bool(row and tuple(row[2:5]) == tuple(actual))
        return {"code": code, "adjust": adjust, "start_date": actual[0],
                "end_date": actual[1], "rows": actual[2], "updated_at": row[5] if current else None,
                "metadata_status": "current" if current else "recovered_from_bars",
                "coverage_basis": "observed_price_bounds"}

    def covers(self, code, start, end, adjust="qfq"):
        """Observed price bounds cover [start,end]; local calendar verifies internal sessions.

        Bounds alone do not establish absence of internal gaps when no exchange
        calendar was supplied. get_meta exposes that basis explicitly.
        """
        meta = self.get_meta(code, adjust)
        if meta is None:
            return False
        bounded = bool(meta["start_date"] and meta["end_date"]
                       and meta["start_date"] <= start and meta["end_date"] >= end)
        if not bounded:
            return False
        calendar_file = (load_params().get("data", {}) or {}).get("trade_calendar_file")
        if not calendar_file:
            return True
        try:
            import json
            from data.config import BASE
            path = Path(calendar_file)
            path = path if path.is_absolute() else BASE / path
            calendar = json.loads(path.read_text(encoding="utf-8"))
            entries = calendar.get("sessions", calendar.get("dates", [])) if isinstance(calendar, dict) else calendar
            sessions = set()
            available = set()
            for entry in entries:
                raw = entry.get("date", entry.get("cal_date")) if isinstance(entry, dict) else entry
                day = pd.Timestamp(str(raw)).strftime("%Y-%m-%d")
                available.add(day)
                if (not isinstance(entry, dict) or str(entry.get("is_open", 1)).lower() in {"1", "true"}) and start <= day <= end:
                    sessions.add(day)
            if not available or min(available) > start or max(available) < end:
                return False
            con = self._conn()
            try:
                found = {row[0] for row in con.execute(
                    "SELECT date FROM daily_bar WHERE code=? AND adjust=? AND date>=? AND date<=?",
                    (str(code).upper(), adjust, start, end))}
            finally:
                con.close()
            return sessions.issubset(found)
        except (OSError, ValueError, TypeError, AttributeError):
            return False


def _st_value(value):
    """未知ST状态保持NULL，避免把数据缺失伪造成正常股票。"""
    if value is None or pd.isna(value):
        return None
    parsed = int(value)
    if parsed not in (0, 1):
        raise ValueError("is_st 只能为0/1或缺失")
    return parsed


def _f(x):
    """转 float，NaN/None → None（SQLite 存 NULL）"""
    if x is None:
        return None
    try:
        v = float(x)
        return v if v == v else None  # NaN → None
    except (TypeError, ValueError):
        return None


def minute_download_root() -> Path:
    """分钟数据下载根目录（用户每日 7z 增量数据位置）。

    优先级：环境变量 LWQUANT_MINUTE_DIR > <repo>/data_m_dir（本机私有目录，2026-09-09 起）
            > <repo>/data/minute/download（历史默认）。
    用于替代散落在各脚本里的 data/minute/download 相对路径/反斜杠硬编码。
    """
    env = os.environ.get("LWQUANT_MINUTE_DIR")
    if env:
        return Path(env)
    base = Path(__file__).resolve().parent.parent
    # ★2026-09-09：data_m_dir 为本机私有分钟数据目录（.gitignore 已排除，勿提交 GitHub）。
    #   仅当目录存在且非空（有实际数据文件/子目录，忽略 .DS_Store 之类）时才优先使用，
    #   避免空目录抢占导致仍放在 data/minute/download 的其它数据被误判缺失。
    _m = base / "data_m_dir"
    try:
        if _m.is_dir() and any(p.name != ".DS_Store" for p in _m.iterdir()):
            return _m
    except OSError:
        pass
    return base / "data" / "minute" / "download"
