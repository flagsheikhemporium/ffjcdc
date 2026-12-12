# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""Read-only API facade. Domain services live in deck/services/.

Every public read includes request-local availability and source evidence. HTTP
commands (backtests, approvals and updates) have separate explicit write paths.
"""
import glob
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from data.cache import CACHE_DIR
from deck.services.artifacts import observe, payload, read_source, read_path as _read_path, record_failure as _record_failure

_fwd_cache = {"ts": 0, "data": None}
_cal_cache = {"ts": 0, "data": None}   # ★#150 日历缓存（数据源版本 5min）
_alrt_cache = {"ts": 0, "data": None}  # ★#150 预警缓存（数据源版本 2min）
_chain_cache = {"ts": 0, "data": None} # ★#150 决策链缓存（数据源版本 2min）


def _latest_file(pattern: str, subdir: str = "logs") -> Path:
    return read_source(BASE, pattern, subdir)[0]


def _read(pattern: str, subdir: str = "logs") -> dict:
    return payload(read_source(BASE, pattern, subdir)[1])


def _bars_version():
    """Include WAL changes; a read cache cannot assume the main DB is immutable."""
    version = []
    for path in (CACHE_DIR / "bars.db", CACHE_DIR / "bars.db-wal"):
        try:
            stat = path.stat()
            version.append((str(path), stat.st_mtime_ns, stat.st_size))
        except OSError:
            version.append((str(path), None, None))
    return tuple(version)


@observe
def live_forward(force: bool = False) -> dict:
    from deck.services.portfolios import live_forward as implementation
    return implementation(sys.modules[__name__], force)


@observe
def live_factors() -> dict:
    from deck.services.research import live_factors as implementation
    return implementation(sys.modules[__name__])


@observe
def live_audit() -> dict:
    from deck.services.research import live_audit as implementation
    return implementation(sys.modules[__name__])


@observe
def live_opp() -> dict:
    from deck.services.opportunities import live_opp as implementation
    return implementation(sys.modules[__name__])


@observe
def live_watch() -> dict:
    from deck.services.portfolios import live_watch as implementation
    return implementation(sys.modules[__name__])


@observe
def live_holdings() -> dict:
    from deck.services.portfolios import live_holdings as implementation
    return implementation(sys.modules[__name__])


@observe
def portfolio_pnl() -> dict:
    from deck.services.portfolios import portfolio_pnl as implementation
    return implementation(sys.modules[__name__])


@observe
def live_tech() -> dict:
    from deck.services.opportunities import live_tech as implementation
    return implementation(sys.modules[__name__])


@observe
def live_pools() -> dict:
    from deck.services.portfolios import live_pools as implementation
    return implementation(sys.modules[__name__])


@observe
def live_pool() -> dict:
    from deck.services.portfolios import live_pool as implementation
    return implementation(sys.modules[__name__])


@observe
def live_alerts() -> dict:
    from deck.services.monitoring import live_alerts as implementation
    return implementation(sys.modules[__name__])


@observe
def live_funnel() -> dict:
    from deck.services.portfolios import live_funnel as implementation
    return implementation(sys.modules[__name__])


@observe
def live_turnlow_top(top_n: int = 20) -> dict:
    from deck.services.portfolios import live_turnlow_top as implementation
    return implementation(sys.modules[__name__], top_n)


@observe
def portfolio_perf() -> dict:
    from deck.services.portfolios import portfolio_perf as implementation
    return implementation(sys.modules[__name__])


@observe
def live_actions() -> dict:
    from deck.services.portfolios import live_actions as implementation
    return implementation(sys.modules[__name__])


@observe
def live_brief() -> dict:
    from deck.services.monitoring import live_brief as implementation
    return implementation(sys.modules[__name__])


@observe
def live_calendar() -> dict:
    from deck.services.market import live_calendar as implementation
    return implementation(sys.modules[__name__])


@observe
def live_validation() -> dict:
    from deck.services.research import live_validation as implementation
    return implementation(sys.modules[__name__])


# ★2026-08-13 #308：市场基准中位数缓存（_mkt_median 结果确定，跨请求复用——
#   原 JOIN daily_bar 自连接 1866 万行全表扫 1.5s/次，_batch_review_payload 6 次 = 9s 是 portal_dash 慢的根源）
_mkt_median_cache = {}
# 磁盘持久化：跨重启复用（deck_server 重启后冷启动免 6 次全表扫 ≈17s）
_MKT_CACHE_FILE = BASE / "logs" / "mkt_median_cache.json"
try:
    if _MKT_CACHE_FILE.exists():
        _loaded = json.loads(_MKT_CACHE_FILE.read_text(encoding="utf-8"))
        for _k, _v in _loaded.items():
            _parts = str(_k).split("|")
            if len(_parts) == 2:
                _mkt_median_cache[(_parts[0], _parts[1])] = _v
except Exception:
    pass
# live_validation 缓存（键 = pitch_track_pool mtime，消除 live_brief 内 2 次重复计算）
_validation_cache = {"ver": None, "ts": 0.0, "data": None}


def _batch_review_payload(entries: list) -> dict:
    from deck.services.research import _batch_review_payload as implementation
    return implementation(sys.modules[__name__], entries)


def _verdict_history(days: int = 60) -> dict:
    from deck.services.research import _verdict_history as implementation
    return implementation(sys.modules[__name__], days)


@observe
def live_review() -> dict:
    from deck.services.research import live_review as implementation
    return implementation(sys.modules[__name__])


_minute_meta_cache = {"ts": 0, "k5": "", "i1": ""}


def _minute_node() -> dict:
    from deck.services.monitoring import _minute_node as implementation
    return implementation(sys.modules[__name__])


def _extract_content_date(name: str, data) -> str:
    from deck.services.monitoring import _extract_content_date as implementation
    return implementation(sys.modules[__name__], name, data)


@observe
def live_chain() -> dict:
    from deck.services.monitoring import live_chain as implementation
    return implementation(sys.modules[__name__])


@observe
def live_chain_refresh() -> dict:
    from deck.services.monitoring import live_chain_refresh as implementation
    return implementation(sys.modules[__name__])


@observe
def live_factor_perf() -> dict:
    from deck.services.research import live_factor_perf as implementation
    return implementation(sys.modules[__name__])


# ══════════════════════════════════════════════════════════════════
# ★2026-08-13 #313：因子综合排名（Pitch v3 落地——回测 ICIR + 实测远期加权增强）
# 综合排名分 = 回测排名 ×(1-live_eff) + 实战排名 ×live_eff
#   live_eff = live_w × min(1, n_pitch/min_live_samples)  实测样本越多，实战权重越大
#   实战强（正收益）的因子排名被拉前 → 影响 pitch 优先级（实测优先于回测的 Pitch v3 精神）
# ══════════════════════════════════════════════════════════════════
@observe
def live_factor_ranking() -> dict:
    from deck.services.research import live_factor_ranking as implementation
    return implementation(sys.modules[__name__])


# ★2026-08-13 #319：数据库面板（unified.db 关键表内容浏览——因子实战库 + 加权结果）
# 总指挥诉求：实战远期效果入数据库（factor_agg/factor_pitch）→ 面板直接看数据 + 加权结果
@observe
def live_db_view() -> dict:
    from deck.services.catalogs import live_db_view as implementation
    return implementation(sys.modules[__name__])


# ★2026-08-13 #323：因子池 UI 数据包接入（外包 output/ui_data/ 5 个 JSON）
#   用途分层/生命周期/相关性/FRC 规则/数据时效——总指挥"因子池做好了就等你接入"
_UI_DATA_DIR = Path("data/factorpool/output/ui_data")


def _clean_nan(o):
    from deck.services.research import _clean_nan as implementation
    return implementation(sys.modules[__name__], o)


@observe
def live_factor_ui_pack() -> dict:
    from deck.services.research import live_factor_ui_pack as implementation
    return implementation(sys.modules[__name__])


# ★2026-08-13 #329 A股择时轮动日历（总指挥"还欠我"）——F3 风格状态机数据源
_STYLE_STATE_CSV = Path("data/factorpool/output/f3_style_state.csv")


@observe
def live_rotation_calendar() -> dict:
    from deck.services.market import live_rotation_calendar as implementation
    return implementation(sys.modules[__name__])


@observe
def live_strong_hits() -> dict:
    from deck.services.research import live_strong_hits as implementation
    return implementation(sys.modules[__name__])


@observe
def live_auction() -> dict:
    from deck.services.market import live_auction as implementation
    return implementation(sys.modules[__name__])


# ══════════════════════════════════════════════════════════════════
# ★2026-08-12 #155 择时面板深度打磨（timing_dash）
# 聚合：/api/timing 全字段 + regime 近12月序列（sparkline）+ calendar_hook
# 当前窗口/未来预告 + CAL 月收益 bonus（#154 补落地）+ 拥挤度/温度 + 新鲜度
# ══════════════════════════════════════════════════════════════════
_td_cache = {"ts": 0, "data": None, "ver": None}


@observe
def live_timing_dash() -> dict:
    from deck.services.market import live_timing_dash as implementation
    return implementation(sys.modules[__name__])


# ══════════════════════════════════════════════════════════════════
# ★2026-08-12 #158 S8 因子池页聚合（factor_dash）
# 全景区：manifest 全因子（category/direction/icir/status/usage）
# 健康：health CSV（icir20/60/120 + ic60_short 衰减预警）
# 反向信号：daily CSV 6 flag 命中数 + crowding + FRC risk_multiplier
# 衰减预警：health ⚠️ 因子列表 + 新因子培育（manifest 最近 2 周）
# ══════════════════════════════════════════════════════════════════
_fd_cache = {"ts": 0, "data": None}


@observe
def live_factor_dash() -> dict:
    from deck.services.research import live_factor_dash as implementation
    return implementation(sys.modules[__name__])


# ══════════════════════════════════════════════════════════════════
# ★2026-08-12 #163 阶段 3：门户 1 API 聚合（portal_dash）
# 门户 JS 原 3 次 fetch（chain/timing/pools）→ 1 次，全部走缓存（4ms 级）
# ══════════════════════════════════════════════════════════════════
_pd_cache = {"ts": 0, "data": None}


@observe
def live_portal_dash() -> dict:
    from deck.services.portal import live_portal_dash as implementation
    return implementation(sys.modules[__name__])


# ══════════════════════════════════════════════════════════════════
# ★2026-08-12 #165 阶段 3.5：枚举动态下发（enums）
# 前端不硬编码类型/分类中文名——registry + manifest + signal_family 动态构建，
# 新因子/新类型自动出现（可塑性设计，免改前端）
# ══════════════════════════════════════════════════════════════════
_enums_cache = {"ts": 0, "data": None}


@observe
def live_enums() -> dict:
    from deck.services.catalogs import live_enums as implementation
    return implementation(sys.modules[__name__])


# ══════════════════════════════════════════════════════════════════
# ★2026-08-13 #310：数据资产概览（unified.db asset_inventory + data_lineage + 表统计）
# 供"数据"页可读——动态数据库（整合库）的可视化入口
# ══════════════════════════════════════════════════════════════════
_data_assets_cache = {"ts": 0.0, "data": None}


@observe
def live_data_assets() -> dict:
    from deck.services.catalogs import live_data_assets as implementation
    return implementation(sys.modules[__name__])


# ══════════════════════════════════════════════════════════════════
# ★2026-08-14 盘中实时行情（用户需求：数据实时更新）
#   新浪全市场实时快照（akshare stock_zh_a_spot，5542 只，~12s）→ 市场实时指标
#   60s 缓存（盘中频繁请求不重复拉；非交易时段自动降级返回最近快照）
# ══════════════════════════════════════════════════════════════════
_rt_cache = {"ts": 0.0, "data": None, "err": None}


def _is_market_open() -> bool:
    from deck.services.market import _is_market_open as implementation
    return implementation(sys.modules[__name__])


@observe
def live_realtime() -> dict:
    from deck.services.market import live_realtime as implementation
    return implementation(sys.modules[__name__])


# ══════════════════════════════════════════════════════════════════
# ★2026-08-14 API 接口状态探测（用户需求："再做一个API接口状态的信息块"）
# 并发 HTTP 自探测全部 /api 端点：每个端点 200/耗时/错误 → 门户"API 接口状态"块
# 60s 缓存（与 realtime 同级）；失败端点保留上次状态 + 标注
# ══════════════════════════════════════════════════════════════════
_ep_cache = {"ts": 0.0, "data": None, "err": None}

# 全部探测端点（只读；排除 export_data 内部子进程导出、stock_check 个股重查询——非稳态端点）
_ENDPOINTS = [
    "/api/live/portal_dash", "/api/live/chain", "/api/live/pools",
    "/api/live/timing_dash", "/api/live/factor_dash", "/api/live/brief",
    "/api/live/factors", "/api/live/opp", "/api/live/tech",
    "/api/live/holdings", "/api/live/alerts", "/api/live/funnel",
    "/api/live/actions", "/api/live/calendar", "/api/live/validation",
    "/api/live/review", "/api/live/strong_hits", "/api/live/watch",
    "/api/live/forward", "/api/live/audit", "/api/live/pool",
    "/api/live/enums", "/api/live/data_assets", "/api/live/factor_ranking",
    "/api/live/db_view", "/api/live/factor_ui_pack",
    "/api/live/rotation_calendar", "/api/live/auction", "/api/live/realtime",
    "/api/live/factor_perf", "/api/pitch_v2", "/api/tech_pitch",
    "/api/portfolio", "/api/daily_report", "/api/system_live",
    "/api/decisions",
]


def _probe_one(path: str, port: int = 8787) -> dict:
    from deck.services.monitoring import _probe_one as implementation
    return implementation(sys.modules[__name__], path, port)


@observe
def live_endpoints(port: int = 8787) -> dict:
    from deck.services.monitoring import live_endpoints as implementation
    return implementation(sys.modules[__name__], port=port)


@observe
def live_wufu_rotation() -> dict:
    from deck.services.market import live_wufu_rotation as implementation
    return implementation(sys.modules[__name__])


if __name__ == "__main__":
    print(json.dumps(live_pools(), ensure_ascii=False, indent=1)[:400])
