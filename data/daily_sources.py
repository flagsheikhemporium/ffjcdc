# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""Bounded, resumable daily-source routing. Importing this module performs no I/O."""
import argparse
import csv
import hashlib
import json
import multiprocessing
import sqlite3
import sys
import threading
import time
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import numpy as np
import pandas as pd

from data.cache import CACHE_DIR, DailyCache
from data.config import load_config, load_params
from data.pipeline_runtime import atomic_json, data_freshness, process_lock


def _path(value):
    path = Path(value)
    return path if path.is_absolute() else BASE / path


def capabilities(config=None):
    config = config if config is not None else load_config("daily_sources")
    params = load_params().get("data", {}) or {}
    sources = []
    for name in config.get("order", []):
        entry = dict((config.get("sources") or {}).get(name) or {})
        requirement = entry.get("requires")
        entry.update(id=name, configured=bool(not requirement or params.get(requirement)),
                     enabled=bool(entry.get("enabled")))
        sources.append(entry)
    covered = {market for source in sources if source["enabled"] and source["configured"]
               for market in source.get("markets", [])}
    requested = (config.get("universe") or {}).get("markets", [])
    return {"sources": sources, "coverage_gaps": sorted(set(requested) - covered),
            "run_budget_s": config.get("run_budget_s"), "batch_size": config.get("batch_size")}


def align_to_cached_qfq(incoming, cached, minimum_points=3, tolerance=0.005, append_only=True):
    """Align new provider qfq prices to the established local price basis.

    Old bars are never overwritten. Multiple overlapping closes must imply the
    same scale; missing or conflicting anchors reject this provider's append.
    """
    frame = incoming.copy()
    required = {"date", "open", "high", "low", "close"}
    if not required.issubset(frame.columns):
        raise ValueError("供应商缺少日线必需字段")
    frame["date"] = pd.to_datetime(frame["date"], errors="raise").dt.strftime("%Y-%m-%d")
    frame = frame.sort_values("date").drop_duplicates("date", keep="last").reset_index(drop=True)
    for column in ("open", "high", "low", "close"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
        if not np.isfinite(frame[column]).all() or (frame[column] <= 0).any():
            raise ValueError("供应商价格含缺失值或非正值")
    if ((frame.high < frame[["open", "close", "low"]].max(axis=1)) |
            (frame.low > frame[["open", "close", "high"]].min(axis=1))).any():
        raise ValueError("供应商 OHLC 价格关系异常")
    for column in ("preclose", "volume", "amount", "turn", "pct_chg", "is_st"):
        if column not in frame:
            frame[column] = None
    if cached is None or cached.empty:
        return frame, {"scale": 1.0, "anchor_points": 0, "basis": "new_symbol"}
    old = cached.copy()
    old["date"] = old["date"].astype(str)
    anchors = old[["date", "close"]].merge(frame[["date", "close"]], on="date", suffixes=("_old", "_new"))
    anchors = anchors.dropna()
    anchors = anchors[(anchors.close_old > 0) & (anchors.close_new > 0)]
    required_points = min(int(minimum_points), len(old.dropna(subset=["close"])))
    if len(anchors) < max(1, required_points):
        raise ValueError(f"复权锚点不足（{len(anchors)}/{max(1, required_points)}），拒绝拼接")
    ratios = anchors.close_old.astype(float) / anchors.close_new.astype(float)
    scale = float(ratios.median())
    if not np.isfinite(scale) or scale <= 0 or ((ratios / scale - 1).abs() > tolerance).any():
        raise ValueError("重叠价格的复权基准不一致，拒绝拼接")
    frame = frame[frame.date > old.date.max()].copy() if append_only else frame[~frame.date.isin(old.date)].copy()
    for column in ("open", "high", "low", "close", "preclose"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce") * scale
    return frame, {"scale": scale, "anchor_points": len(anchors), "basis": "cached_qfq"}


def _universe_code(raw):
    """Normalize an A-share identifier without assigning Beijing stocks to SZ."""
    symbol = str(raw).strip().zfill(6)
    if len(symbol) != 6 or not symbol.isdigit():
        return None
    market = ("SH" if symbol.startswith("6") else
              "SZ" if symbol.startswith(("0", "3")) else
              "BJ" if symbol.startswith(("4", "8", "9")) else None)
    return f"{symbol}.{market}" if market else None


def _network_job(connection, source, task, kwargs, close_connection=True):
    """This child only downloads. All database writes remain in the parent."""
    try:
        if task == "universe":
            if source == "baostock":
                import baostock as bs
                login = bs.login()
                if login.error_code != "0":
                    raise RuntimeError(login.error_msg)
                query = bs.query_stock_basic()
                if query.error_code != "0":
                    raise RuntimeError(query.error_msg)
                codes = []
                while query.next():
                    row = dict(zip(query.fields, query.get_row_data()))
                    raw = row.get("code", "")
                    if row.get("type") == "1" and row.get("status") == "1" and raw[:3] in ("sh.", "sz."):
                        codes.append(raw[3:] + "." + raw[:2].upper())
                value = codes
            elif source == "akshare":
                import akshare as ak
                table = ak.stock_info_a_code_name()
                value = [normalized for code in table["code"] if (normalized := _universe_code(code))]
            else:
                raise ValueError("此源未提供股票列表适配器")
        elif source == "tencent":
            from data.fetcher_tencent import fetch_daily
            value = fetch_daily(kwargs["code"], kwargs["start"], kwargs["end"], "qfq")
        elif source == "baostock":
            from data.fetcher_baostock import fetch_daily
            value = fetch_daily(kwargs["code"], kwargs["start"], kwargs["end"], "qfq", max_retry=1)
        elif source == "akshare":
            from data.fetcher_akshare import fetch_daily
            value = fetch_daily(kwargs["code"], kwargs["start"], kwargs["end"], "qfq", retries=0)
        elif source == "tushare":
            from data.fetcher_tushare import get_adj_factor, get_daily, get_daily_basic
            code, start, end = kwargs["code"], kwargs["start"], kwargs["end"]
            raw = get_daily(code, start, end)
            factors = get_adj_factor(code, start, end)
            if raw is None or raw.empty:
                value = pd.DataFrame()
            else:
                if factors is None or factors.empty:
                    raise ValueError("Tushare复权因子缺失，拒绝按未复权价格写入")
                value = raw.merge(factors[["trade_date", "adj_factor"]], on="trade_date", how="left").sort_values("trade_date")
                if value.adj_factor.isna().any() or (value.adj_factor <= 0).any():
                    raise ValueError("Tushare复权因子覆盖不全")
                scale = value.adj_factor / value.adj_factor.iloc[-1]
                value = value.rename(columns={"trade_date": "date", "vol": "volume", "pre_close": "preclose"})
                for column in ("open", "high", "low", "close", "preclose"):
                    value[column] = pd.to_numeric(value[column], errors="coerce") * scale
                value["is_st"] = None
                value["turn"] = None
                try:
                    basic = get_daily_basic(code, start_date=start, end_date=end)
                    if basic is not None and not basic.empty and "turnover_rate" in basic:
                        value["turn"] = value["date"].map(dict(zip(basic.trade_date, basic.turnover_rate)))
                except Exception:
                    pass
                value["date"] = pd.to_datetime(value["date"]).dt.strftime("%Y-%m-%d")
        else:
            raise ValueError(f"未知日线源适配器: {source}")
        connection.send((True, value))
    except Exception as exc:
        connection.send((False, f"{type(exc).__name__}: {exc}"))
    finally:
        if close_connection:
            connection.close()


def _network_worker(connection):
    """每个下载线程独占一个网络进程，重复请求复用登录与模块加载。"""
    try:
        while True:
            request = connection.recv()
            if request is None:
                return
            _network_job(connection, *request, close_connection=False)
    except (EOFError, BrokenPipeError):
        pass
    finally:
        connection.close()


class DownloadPool:
    """有界网络进程池。超时进程立即销毁，下次请求创建全新会话。"""
    def __init__(self):
        self.local = threading.local()
        self.sessions = []
        self.lock = threading.Lock()

    @staticmethod
    def _close(session):
        process, connection = session
        connection.close()
        if process.is_alive():
            process.terminate()
        process.join(timeout=2)
        if process.is_alive():
            process.kill()
            process.join(timeout=2)

    def __call__(self, source, task, timeout, **kwargs):
        session = getattr(self.local, "session", None)
        if session is None:
            context = multiprocessing.get_context("spawn")
            parent, child = context.Pipe(duplex=True)
            process = context.Process(target=_network_worker, args=(child,), daemon=True)
            try:
                process.start()
            except BaseException:
                parent.close()
                child.close()
                raise
            child.close()
            session = self.local.session = (process, parent)
            with self.lock:
                self.sessions.append(session)
        try:
            session[1].send((source, task, kwargs))
            if not session[1].poll(max(0.01, timeout)):
                raise TimeoutError(f"{source} {task} 超时({timeout:.1f}s)")
            ok, value = session[1].recv()
        except BaseException:
            self._close(session)
            self.local.session = None
            with self.lock:
                self.sessions.remove(session)
            raise
        if not ok:
            raise RuntimeError(value)
        return value

    def close(self):
        with self.lock:
            sessions, self.sessions = self.sessions, []
        for session in sessions:
            self._close(session)


class SourceGuard:
    """供应商限并发与跨批次断路；价格锚点冲突不归因于网络。"""
    def __init__(self, config, sources, workers):
        self.cfg = config.get("circuit_breaker", {})
        self.path = _path(self.cfg["backoff_file"]) if self.cfg.get("backoff_file") else None
        self.lock = threading.Lock()
        self.state = {}
        if self.path:
            try:
                self.state = json.loads(self.path.read_text(encoding="utf-8")).get("sources", {})
            except (OSError, ValueError, AttributeError):
                pass
        self.semaphores = {source["id"]: threading.BoundedSemaphore(
            max(1, min(workers, int(source.get("parallel_limit", workers))))) for source in sources}

    def available(self, name):
        with self.lock:
            return float(self.state.get(name, {}).get("blocked_until_epoch", 0)) <= time.time()

    def record(self, source, error=None):
        name = source["id"]
        with self.lock:
            current = self.state.setdefault(name, {})
            if error is None:
                changed = bool(current.get("failures") or current.get("blocked_until_epoch") or current.get("reason"))
                current["failures"] = 0
                current.pop("blocked_until_epoch", None)
                current.pop("reason", None)
                if changed and self.path:
                    atomic_json(self.path, {"sources": self.state, "updated_at": datetime.now().isoformat()})
                return
            message = str(error)
            text = message.lower()
            immediate = any(str(pattern).lower() in text for pattern in source.get("stop_error_patterns", []))
            network = any(str(pattern).lower() in text for pattern in self.cfg.get("network_error_patterns", []))
            if not immediate and not network:
                return
            current["failures"] = int(current.get("failures", 0)) + 1
            if immediate or current["failures"] >= int(self.cfg.get("failure_threshold", 3)):
                current.update(blocked_until_epoch=time.time() + float(self.cfg.get("cooldown_s", 1800)),
                               reason=message[:250])
                if self.path:
                    atomic_json(self.path, {"sources": self.state, "updated_at": datetime.now().isoformat()})

    def snapshot(self):
        with self.lock:
            return {name: {**entry, "circuit_open": float(entry.get("blocked_until_epoch", 0)) > time.time()}
                    for name, entry in self.state.items()}


def _download(source, task, timeout, **kwargs):
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_network_job, args=(sender, source, task, kwargs), daemon=True)
    try:
        process.start()
        sender.close()
        if not receiver.poll(max(0.01, timeout)):
            raise TimeoutError(f"{source} {task} 超时({timeout:.1f}s)")
        ok, value = receiver.recv()
        if not ok:
            raise RuntimeError(value)
        return value
    finally:
        receiver.close()
        sender.close()
        if process.pid:
            if process.is_alive():
                process.terminate()
            process.join(timeout=2)
            if process.is_alive():
                process.kill()
                process.join(timeout=2)


def _read_universe(cache_dir):
    path = Path(cache_dir) / "stock_basic.db"
    if not path.is_file():
        return []
    try:
        with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as connection:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(stock_basic)")}
            if "code" not in columns:
                return []
            where = " WHERE status='1'" if "status" in columns else ""
            return [row[0] for row in connection.execute("SELECT code FROM stock_basic" + where)]
    except sqlite3.Error:
        return []


def _known_delisted_codes(config, cache_dir, expected):
    """Only dated, independently sourced termination events can remove fallbacks."""
    settings = config.get("universe", {})
    path = Path(settings.get("delisted_events_file", "delisted_list.csv"))
    path = path if path.is_absolute() else Path(cache_dir) / path
    accepted = set(settings.get("delisted_event_sources", []))
    result = set()
    try:
        cutoff = datetime.strptime(expected, "%Y-%m-%d").date()
        with path.open(encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                try:
                    ended = datetime.strptime(row["终止上市日期"], "%Y-%m-%d").date()
                    code = row["std_code"]
                    if (ended <= cutoff and row.get("source") in accepted and isinstance(code, str) and
                            row.get("source_url") and code.endswith("." + row["market"])):
                        result.add(code)
                except (ValueError, KeyError, TypeError):
                    continue
    except (OSError, ValueError):
        pass
    return result


def _reference_universe(config, cache_dir, expected, now=None):
    directory = Path(config.get("reference_universe_dir", "reference"))
    directory = directory if directory.is_absolute() else Path(cache_dir) / directory
    requested = config.get("universe", {}).get("markets", [])
    maximum_age = int(config.get("universe", {}).get("max_age_days", 7))
    target = datetime.fromisoformat(expected).date()
    current = (now or datetime.fromisoformat(expected)).date()
    codes, verified, candidates, errors = [], [], [], []
    excluded = {}
    for market in requested:
        path = directory / f"active_universe_{market}.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            as_of = datetime.fromisoformat(payload["as_of"]).date()
            age = (current - as_of).days
            entries = payload["codes"]
            if (payload.get("status") != "success" or not 0 <= age <= maximum_age or
                    not isinstance(entries, list) or not entries or len(entries) != int(payload["count"]) or
                    len(set(entries)) != len(entries) or
                    any(not str(code).endswith("." + market) for code in entries)):
                raise ValueError("名单状态、日期、市场或条数不可验证")
            stocks = payload.get("stocks")
            # A directory downloaded this morning can describe the last close,
            # provided exact listing dates exclude today's newly listed names.
            # It remains an operational directory, never a historical census.
            if stocks is not None:
                if (not isinstance(stocks, list) or len(stocks) != len(entries) or
                        {row["std_code"] for row in stocks} != set(entries)):
                    raise ValueError("股票清单上市信息不完整")
                listed = {row["std_code"]: datetime.fromisoformat(row["listed_date"]).date() for row in stocks}
                eligible = [code for code in entries if listed[code] <= target]
                excluded[market] = len(entries) - len(eligible)
                entries = eligible
            elif as_of > target:
                raise ValueError("较新目录缺上市日期，不能核验目标日证券范围")
            if as_of > target and not 0 <= (current-target).days <= maximum_age:
                raise ValueError("当前目录不能用于历史证券全集")
            codes.extend(entries)
            verified.append(market)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            errors.append(f"{market}独立股票清单不可用: {type(exc).__name__}")
            # 官方搜索建议可补候选，仍保留目录完整性缺口。
            try:
                fallback = json.loads((directory / f"active_universe_{market}_candidates.json").read_text(encoding="utf-8"))
                fallback_day = datetime.fromisoformat(fallback["as_of"]).date()
                age = (current - fallback_day).days
                entries = fallback["codes"]
                if (fallback.get("status") == "available_unverified" and fallback_day <= target and 0 <= age <= maximum_age and
                        entries and len(set(entries)) == int(fallback["count"]) and
                        all(str(code).endswith("." + market) for code in entries)):
                    codes.extend(entries)
                    candidates.append(market)
            except (OSError, ValueError, KeyError, TypeError):
                pass
    return codes, {"source": "exchange_reference", "verified_markets": verified,
                   "candidate_markets": candidates,
                   "scope": "current_operational_directory_not_historical_census",
                   "excluded_not_yet_listed": excluded,
                   "coverage_gaps": sorted(set(requested) - set(verified)), "messages": errors}


def run_update(config=None, cache=None, codes=None, now=None, clock=None, download=None):
    config = config if config is not None else load_config("daily_sources", strict=True)
    clock = clock or time.monotonic
    owned_download = download is None
    download = download or _download
    started = clock()
    deadline = started + float(config["run_budget_s"])
    timeout = float(config["per_symbol_timeout_s"])
    minimum_request_budget = min(timeout, float(config.get("minimum_request_budget_s", 1)))
    batch_size = int(config["batch_size"])
    workers = int(config.get("parallel_workers", 1))
    if not 1 <= workers <= 16:
        raise ValueError("并发下载数必须在1到16之间")
    if not np.isfinite([timeout, deadline, minimum_request_budget]).all() or timeout <= 0 or minimum_request_budget <= 0 or batch_size <= 0 or deadline <= started:
        raise ValueError("日线源批次和时间预算必须为正")
    cache = cache if cache is not None else DailyCache()
    info = capabilities(config)
    active = [source for source in info["sources"] if source["enabled"] and source["configured"]]
    freshness = data_freshness(cache.db_path, now=now)
    expected = freshness["expected_date"]
    checkpoint_path = _path(config["checkpoint_file"])
    messages, source_results = [], []
    universe_info = {"source": "explicit_codes", "coverage_gaps": [], "verified_markets": []}
    if codes is None:
        codes, universe_info = _reference_universe(config, cache.db_path.parent, expected, now or datetime.now())
        # 只有缺少独立清单的市场才回退旧列表，且保留“未核验”缺口。
        legacy = [code for code in _read_universe(cache.db_path.parent)
                  if str(code).split(".")[-1] not in universe_info["verified_markets"]]
        ended = _known_delisted_codes(config, cache.db_path.parent, expected)
        universe_info["excluded_delisted_fallback"] = sorted(set(legacy) & ended)
        codes.extend(code for code in legacy if code not in ended)
        messages.extend(universe_info["messages"])
        universe_path = _path(config["universe_file"])
        if not codes and universe_path.exists():
            saved = json.loads(universe_path.read_text(encoding="utf-8"))
            codes = saved.get("codes", [])
        if not codes:
            for source in active:
                remaining = deadline - clock()
                if not source.get("universe") or remaining <= 0:
                    continue
                try:
                    codes = download(source["id"], "universe", min(timeout, remaining))
                    if codes:
                        atomic_json(universe_path, {"source": source["id"], "codes": codes, "updated_at": datetime.now().isoformat()})
                        break
                except Exception as exc:
                    messages.append(str(exc)[:200])
        # A saved fallback or a provider fallback must not reintroduce a dated
        # termination after the old stock_basic entries were filtered above.
        universe_info["excluded_delisted_fallback"] = sorted(
            set(universe_info["excluded_delisted_fallback"]) | (set(codes) & ended))
        codes = [code for code in codes if code not in ended]
    universe_config = config.get("universe", {})
    markets = set(universe_config.get("markets", []))
    excluded = tuple(universe_config.get("exclude_prefixes", []))
    codes = sorted({str(code).upper() for code in (codes or []) if str(code).upper().split(".")[-1] in markets
                    and not (excluded and str(code).startswith(excluded))})
    signature = hashlib.sha256("\n".join(codes).encode()).hexdigest()
    checkpoint = {}
    try:
        checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    # 跨日继续覆盖剩余标的，不能每天重置到首批导致尾部永远不更新。
    cursor = int(checkpoint.get("next_index", 0)) if checkpoint.get("universe_signature") == signature else 0
    cursor = cursor if 0 <= cursor < len(codes) else 0
    attempted = written = 0
    rejected = []
    source_guard = SourceGuard(config, active, workers)
    with sqlite3.connect(Path(cache.db_path).resolve().as_uri() + "?mode=ro", uri=True) as connection:
        already_current = {row[0] for row in connection.execute(
            "SELECT DISTINCT code FROM daily_bar WHERE adjust='qfq' AND date=?", (expected,))}

    def fetch(code, cached, latest):
        # 下载线程不读写数据库；每次网络调用另有可终止的隔离进程。
        start = ((datetime.fromisoformat(latest) - timedelta(days=int(config["anchor_overlap_days"]))).date().isoformat()
                 if latest else (datetime.fromisoformat(expected) - timedelta(days=int(config["initial_lookback_days"]))).date().isoformat())
        entries = []
        for source in active:
            remaining = deadline - clock()
            if code.split(".")[-1] not in source.get("markets", []) or remaining <= 0:
                continue
            entry = {"source": source["id"], "code": code}
            if not source_guard.available(source["id"]):
                entries.append({**entry, "status": "skipped", "reason": "供应商断路冷却，未再次请求"})
                continue
            try:
                semaphore = source_guard.semaphores[source["id"]]
                if not semaphore.acquire(timeout=max(0, remaining)):
                    raise TimeoutError("供应商并发等待超出本轮预算")
                try:
                    remaining = deadline - clock()
                    if remaining < minimum_request_budget or not source_guard.available(source["id"]):
                        entries.append({**entry, "status": "skipped", "reason": "预算耗尽或供应商断路，未再次请求"})
                        continue
                    frame = download(source["id"], "daily", min(timeout, remaining), code=code, start=start, end=expected)
                    source_guard.record(source)
                finally:
                    semaphore.release()
                if frame is None or frame.empty:
                    raise ValueError("供应商返回空数据")
                aligned, anchor = align_to_cached_qfq(frame, cached, int(config["minimum_anchor_points"]), float(config["anchor_relative_tolerance"]))
                aligned = aligned[aligned.date <= expected]
                if aligned.empty:
                    raise ValueError("无可安全追加的新数据")
                entry.update(status="downloaded", data_date=aligned.date.max(), anchor=anchor)
                entries.append(entry)
                return aligned, entries
            except Exception as exc:
                if clock() >= deadline:
                    entries.append({**entry, "status": "skipped", "reason": "本轮总预算耗尽；不计入供应商故障"})
                    break
                source_guard.record(source, exc)
                entry.update(status="failed", reason=str(exc)[:250])
                entries.append(entry)
                if (config.get("anchor_conflict_policy") == "reject_symbol" and
                        "复权基准不一致" in str(exc)):
                    break
        return None, entries

    # A full-size batch must wrap around a saved middle cursor. Stopping at
    # len(codes) alone leaves the head unvisited when the trading day changes.
    indices = [(cursor + offset) % len(codes) for offset in range(min(len(codes), batch_size))]
    stop = len(indices)
    pending = []
    next_submit = 0
    pool = DownloadPool() if owned_download else None
    if pool is not None:
        download = pool
    with ExitStack() as stack:
        if pool is not None:
            stack.callback(pool.close)
        executor = stack.enter_context(ThreadPoolExecutor(max_workers=workers))
        while pending or (next_submit < stop and clock() < deadline):
            while len(pending) < workers and next_submit < stop and clock() < deadline:
                index = indices[next_submit]
                code = codes[index]
                cached = None if code in already_current else cache.get_daily(code, adjust="qfq")
                latest = str(cached.date.max()) if cached is not None and not cached.empty else None
                future = None if code in already_current or (latest and latest >= expected) else executor.submit(fetch, code, cached, latest)
                pending.append((index, code, future))
                next_submit += 1
            if not pending:
                break
            index, code, future = pending.pop(0)
            if future is not None:
                attempted += 1
                aligned, entries = future.result()
                if aligned is not None:
                    try:
                        count = cache.put_daily(code, aligned, adjust="qfq", source=entries[-1]["source"])
                        written += count
                        entries[-1].update(status="success", written=count)
                    except Exception as exc:
                        entries[-1].update(status="failed", reason=f"缓存写入失败: {exc}")
                        rejected.append(code)
                else:
                    rejected.append(code)
                source_results.extend(entries)
            cursor = index + 1
            atomic_json(checkpoint_path, {"universe_signature": signature, "expected_date": expected,
                                         "next_index": cursor if cursor < len(codes) else 0})
            if future is not None and attempted % 10 == 0:
                atomic_json(_path(config["report_file"]), {"status": "running", "attempted": attempted,
                            "written_rows": written, "next_index": cursor,
                            "universe_count": len(codes), "expected_date": expected,
                            "source_health": source_guard.snapshot(),
                            "updated_at": datetime.now().isoformat(), "rejected_codes": rejected})
    atomic_json(checkpoint_path, {"universe_signature": signature, "expected_date": expected,
                                 "next_index": cursor if cursor < len(codes) else 0})
    freshness = data_freshness(cache.db_path, now=now)
    with sqlite3.connect(Path(cache.db_path).resolve().as_uri() + "?mode=ro", uri=True) as connection:
        current_codes = {row[0] for row in connection.execute(
            "SELECT DISTINCT code FROM daily_bar WHERE adjust='qfq' AND date=?", (expected,))}
    remaining_count = sum(code not in current_codes for code in codes)
    universe_gaps = universe_info["coverage_gaps"]
    result = {"status": "success" if freshness["ok"] and not rejected and not info["coverage_gaps"] and not universe_gaps and not remaining_count else "partial",
              "attempted": attempted, "written_rows": written, "rejected_codes": rejected,
              "source_results": source_results, "coverage_gaps": info["coverage_gaps"],
              "source_health": source_guard.snapshot(),
              "universe": universe_info, "universe_coverage_gaps": universe_gaps,
              "universe_count": len(codes), "next_index": cursor if cursor < len(codes) else 0,
              "remaining_count": remaining_count,
              "freshness": freshness, "data_date": freshness["data_date"],
              "messages": messages, "elapsed_seconds": round(clock() - started, 2)}
    result["updated_at"] = datetime.now().isoformat()
    if not codes:
        result.update(status="failed", reason="股票列表不可用，免费列表接口也未成功；未报告更新成功")
    elif not active:
        result.update(status="failed", reason="没有启用且配置可用的日线源")
    atomic_json(_path(config["report_file"]), result)
    return result


def read_update_status(config=None):
    config = config or load_config("daily_sources")
    path = _path(config["report_file"])
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"status": "unavailable", "reason": "日线更新报告未生成或不可读"}
    result["source_health_at_run"] = result.get("source_health", {})
    live = SourceGuard(config, [], 1).snapshot()
    result["source_health"] = {name: {**entry, "circuit_open": float(entry.get("blocked_until_epoch", 0)) > time.time()}
                               for name, entry in {**result["source_health_at_run"], **live}.items()}
    if result.get("status") == "running" and not (BASE / "logs/daily_sources.lock").exists():
        result = {**result, "status": "interrupted", "reason": "更新已结束但未生成最终报告；保留已提交数据及断点"}
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capabilities", action="store_true")
    parser.add_argument("--allow-pipeline-lock", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.capabilities:
        print(json.dumps(capabilities(), ensure_ascii=False, indent=2))
        return 0
    try:
        with ExitStack() as stack:
            if not args.allow_pipeline_lock:
                stack.enter_context(process_lock(BASE / "data/logs/daily_pipeline.lock"))
            stack.enter_context(process_lock(BASE / "logs/daily_sources.lock"))
            result = run_update()
        print(json.dumps(result, ensure_ascii=False, default=str))
        return 0 if result["status"] == "success" else 1
    except Exception as exc:
        print(json.dumps({"status": "failed", "reason": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
