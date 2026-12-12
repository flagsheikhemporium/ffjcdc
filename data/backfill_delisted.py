# -*- coding: utf-8 -*-
"""Backfill histories for independently sourced terminated A-share listings.

Run data/reference_data.py first. Targets, source/provenance, markets and actual
termination dates come from that independent CSV; current price rows never define
which delisted symbols should exist. Network retrieval uses Baostock. Qfq prices
must align to overlapping cached anchors before filling missing dates.

Policy is configured in reference_data.yaml; qfq anchors use daily_sources.yaml.
--dry-run downloads a configured sample without creating/writing a quote DB.
--status only reads reference/progress files. Full execution writes quote data.
"""
import argparse
import csv
import multiprocessing
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from data.cache import DailyCache
from data.config import load_config, resolve_cache_dir
from data.fetcher_baostock import fetch_daily  # 已修复 isST 解析（F-1）
from data.pipeline_runtime import process_lock

LOG_DIR = BASE / "logs"
PROGRESS_FILE = LOG_DIR / "backfill_delisted_progress.txt"
FAILED_FILE = LOG_DIR / "backfill_delisted_failed.csv"

def settings():
    return load_config("reference_data", strict=True)


def delisted_file():
    return resolve_cache_dir() / settings()["delisted"]["output_file"]


def log(msg):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOG_DIR / "backfill_delisted.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def to_std(code6: str, market=None) -> str:
    """Prefer the official market; an unqualified 9-prefix is Beijing, not SSE."""
    raw = str(code6).strip().upper()
    if "." in raw:
        raw, suffix = raw.rsplit(".", 1)
        market = market or suffix
    if not raw.isdigit() or len(raw) > 6:
        return None
    c = raw.zfill(6)
    if market:
        return f"{c}.{market}" if market in {"SH", "SZ", "BJ"} else None
    if c[0] == "6":
        return f"{c}.SH"
    if c[0] in ("0", "2", "3"):
        return f"{c}.SZ"
    if c[0] in ("4", "8", "9"):
        return f"{c}.BJ"
    return None


def load_targets(limit=None, dry_run=False, path=None):
    """Read independently sourced termination events; suspension is not delisting."""
    policy = settings()["backfill_delisted"]
    start_base = policy["start_date"]
    targets = []
    with open(path or delisted_file(), encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            end = (row.get("终止上市日期") or row.get("delist_date") or "").strip()
            try:
                end = datetime.strptime(end, "%Y-%m-%d").date().isoformat()
            except ValueError:
                continue
            if end < start_base:
                continue
            std = to_std(row.get("std_code") or row.get("code") or row.get("证券代码") or "",
                         row.get("market"))
            if std is None or std.rsplit(".", 1)[1] not in policy["supported_markets"]:
                continue
            security_type = row.get("security_type")
            if security_type and security_type not in policy["security_types"]:
                continue
            start = (row.get("上市日期") or "").strip()
            try:
                start = max(datetime.strptime(start, "%Y-%m-%d").date().isoformat(), start_base)
            except ValueError:
                start = start_base
            targets.append((std, (row.get("公司简称") or row.get("证券简称") or "").strip(),
                            start, end))
    # Source list, not the set of currently cached surviving symbols.
    seen, out = set(), []
    for t in targets:
        if t[0] not in seen:
            seen.add(t[0])
            out.append(t)
    if limit:
        out = out[:limit]
    return out


def fetch_and_store(std_code, start, end, cache: DailyCache, dry_run=False):
    """拉取单只退市股并写缓存；返回 (行数, is_st_1天数)"""
    df = fetch_daily(std_code, start_date=start, end_date=end, adjust="qfq")
    if df is None or df.empty:
        return 0, 0
    n_st = int(df["is_st"].sum()) if "is_st" in df.columns else 0
    if not dry_run:
        store_aligned(cache, std_code, df)
    return len(df), n_st


def store_aligned(cache, std_code, frame):
    """Keep all existing prices and align both earlier/later missing history."""
    from data.daily_sources import align_to_cached_qfq
    policy = load_config("daily_sources", strict=True)
    cached = cache.get_daily(std_code, adjust="qfq")
    aligned, _ = align_to_cached_qfq(
        frame, cached, minimum_points=int(policy["minimum_anchor_points"]),
        tolerance=float(policy["anchor_relative_tolerance"]), append_only=False)
    return cache.put_daily(std_code, aligned, adjust="qfq", source="baostock")


def _worker_fetch(t):
    """子进程 worker：独立 baostock 登录 + 网络拉取（baostock 线程不安全，必须进程隔离，对齐 bulk_loader）
    返回 (std_code, df_or_None, err_or_None)"""
    std, name, start, end = t
    try:
        df = fetch_daily(std, start_date=start, end_date=end, adjust="qfq")
        if df is None or df.empty:
            return std, None, "empty"
        return std, df, None
    except Exception as e:
        return std, None, str(e)[:100]


def run(dry_run=False, limit=None):
    if dry_run:
        return _run(dry_run=True, limit=limit)
    with process_lock(BASE / "data/logs/daily_pipeline.lock"):
        return _run(dry_run=False, limit=limit)


def _run(dry_run=False, limit=None):
    policy = settings()["backfill_delisted"]
    targets = load_targets(limit=limit)
    log(f"{policy['start_date']} 起退市股待补拉 {len(targets)} 只（dry_run={dry_run}）")

    cache = None if dry_run else DailyCache()
    done = set()
    if PROGRESS_FILE.exists():
        done = {l.strip() for l in PROGRESS_FILE.read_text(encoding="utf-8").splitlines() if l.strip()}
    todo = [t for t in targets if t[0] not in done]

    if dry_run:
        log(f"=== dry-run 验证（最多 {policy['dry_run_limit']} 只，只读不写）===")
        total_rows, total_st = 0, 0
        sample = todo[:int(policy["dry_run_limit"])]
        for std, name, start, end in sample:
            n, st = fetch_and_store(std, start, end, cache, dry_run=True)
            total_rows += n
            total_st += st
            log(f"  {std} {name}: [{start}~{end}] {n} 行，is_st=1 {st} 天")
        log(f"dry-run: {len(sample)} 只共 {total_rows} 行 / {total_st} 天 ST；未创建或写入行情库")
        return

    log(f"=== 开始全量补拉 {len(todo)} 只（多进程 {policy['workers']} worker）===")
    start_ts = time.time()
    n_ok = n_rows = n_st_days = 0
    consecutive_fail = fail_rounds = 0
    failed = []

    def store(std, df):
        """写库 + 写锁重试（SQLite 并发写可能 locked）"""
        max_retry = int(policy["write_retries"])
        for attempt in range(max_retry):
            try:
                store_aligned(cache, std, df)
                return True
            except sqlite3.OperationalError as e:
                if "locked" in str(e).lower() and attempt < max_retry - 1:
                    time.sleep(float(policy["write_retry_delay_s"]) * (attempt + 1))
                    continue
                raise

    with multiprocessing.Pool(int(policy["workers"])) as pool:
        for std, df, err in pool.imap_unordered(_worker_fetch, todo, chunksize=int(policy["chunksize"])):
            if err or df is None:
                consecutive_fail += 1
                name = next((x[1] for x in todo if x[0] == std), "")
                failed.append((std, name, err or "empty"))
                log(f"  {std} 失败: {err or '0行'}")
                if consecutive_fail >= int(policy["consecutive_failures"]):
                    log(f"连续失败 {consecutive_fail} 只 → 暂停 {policy['pause_s']} 秒（Baostock 维护/限流）")
                    time.sleep(float(policy["pause_s"]))
                    consecutive_fail = 0
                    fail_rounds += 1
                    if fail_rounds >= int(policy["failed_rounds"]):
                        log(f"{fail_rounds} 轮全失败 → 熔断退出")
                        break
                continue
            n = len(df)
            n_st = int(df["is_st"].sum()) if "is_st" in df.columns else 0
            store(std, df)  # 主进程写库（带写锁重试）
            n_ok += 1
            n_rows += n
            n_st_days += n_st
            consecutive_fail = 0
            with open(PROGRESS_FILE, "a", encoding="utf-8") as pf:
                pf.write(std + "\n")
            if n_ok % 20 == 0:
                log(f"进度 {n_ok}/{len(todo)}，已入库 {n_rows} 行（耗时 {(time.time()-start_ts)/60:.1f} 分钟）")

    el = (time.time() - start_ts) / 60
    log(f"完成: 成功 {n_ok} 只 / {n_rows} 行 / ST {n_st_days} 天，耗时 {el:.1f} 分钟")
    if failed:
        with open(FAILED_FILE, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["code", "name", "reason"])
            w.writerows(failed)
        log(f"失败清单: {FAILED_FILE}（{len(failed)} 只）")
    # 更新 bar_meta 一致性由 DailyCache.put_daily 负责；审计 A3 覆盖率下轮验证


def status():
    done = set()
    if PROGRESS_FILE.exists():
        done = {l.strip() for l in PROGRESS_FILE.read_text(encoding="utf-8").splitlines() if l.strip()}
    total = len(load_targets())
    print(f"进度: {len(done)} / {total}（剩余 {total - len(done)}）")
    if FAILED_FILE.exists():
        print(f"失败清单 {FAILED_FILE} 存在")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="补拉 2019 后退市股（F-2）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args()
    if args.status:
        status()
    else:
        run(dry_run=args.dry_run, limit=args.limit)
