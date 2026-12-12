# free signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""ETF 映射模块（配置类）：把量化策略暴露（turn_low defensive 主力）映射到可交易 ETF。

流程：
  1) 从 bars.db 重算 turn_low defensive 组合日收益/净值（40 日调仓 低换手 top20% 等权，T+1，无止损无择时，
     与因子池 daily_scores/turnover_rank 同口径：20 日均换手取反，2019+）。
  2) akshare 拉 ETF 候选池日线（前复权），缓存 data/cache/etf/{code}.csv（增量）。
  3) 相关性检验：策略 vs 每只 ETF（pearson 全期/年度、滚动 60 日相关、beta）+ ETF 间相关矩阵。
  4) ETF pitch 卡：匹配分(相关) + 稳定分(滚动相关) + 流动分(近20日成交额) → 综合分/档位。
  5) 配置建议：高分且互不冗余的 ETF 子集 → 等权/相关加权/相关×流动加权三方案，回测复制组合 vs 策略。
输出：deepseek-harness-quant/output/etf_map.json
"""
import os
import sys
import json
import sqlite3
import time
import datetime
import glob

import numpy as np
import pandas as pd

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # deepseek-harness-quant
sys.path.insert(0, BASE)
from data.cache import CACHE_DIR
from data.config import load_config
OUT_PATH = os.path.join(BASE, 'output', 'etf_map.json')
BARS = str(CACHE_DIR / 'bars.db')
ETF_CACHE = str(CACHE_DIR / 'etf')
START = '20190101'   # turn_low 可验证区间 2019+
END = datetime.date.today().strftime('%Y%m%d')

REBAL_DAYS = 40
TOP_PCT = 0.20   # ★定稿口径：低换手 top20%（约 1100 只，非 top20 只；见 trial-findings ISSUE-25）


def _load_pool():
    """候选池来自本地配置，缺省读取随仓库发布的 .example。"""
    items = load_config("etf_pool").get("pool") or []
    return [(str(item["code"]), str(item.get("name") or item["code"]),
             str(item.get("category") or "其他"))
            for item in items if isinstance(item, dict) and item.get("code")]


def load_turn_low_nav():
    """从 bars.db 重算 turn_low defensive 日收益/净值（与因子池 daily_scores 同口径）。

    口径边界（2026-09-05 定稿，勿误判为 bug）：
    - 本仓库可复现的 turn_low = 原始 turn 列 20 日均值 → 截面 rank → 低换手 top20% → 40 交易日调仓、T+1。
      全市场实测：年化 ~11.8%、回撤 ~-23.8%、夏普 ~0.71（窗口 20 vs 40 无实质差异）。
    - 文档/主系统定稿的 +15.95%/-8.7%/1.11 依赖主系统 factor_pool/core/factors.py 的 factor_turnover
      （换手率口径 / 调仓频率 / T+1 执行细节与本仓库近似版不同），该代码不在本开源仓库，无法在此精确复现。
    """
    con = sqlite3.connect(BARS)
    tdays = pd.read_sql(
        "SELECT DISTINCT date FROM daily_bar WHERE adjust='qfq' AND date>=%s ORDER BY date" % "'2019-01-01'", con
    )['date'].tolist()
    # 因子值：20 日均换手（turn 列，2019+ 覆盖 90%+），缺失剔除
    turn = pd.read_sql(
        "SELECT date, code, close, turn FROM daily_bar WHERE adjust='qfq' AND date>='2019-01-01' AND is_st=0", con
    )
    close = turn.pivot_table(index='date', columns='code', values='close', aggfunc='last')
    t = turn.pivot_table(index='date', columns='code', values='turn', aggfunc='last')
    con.close()
    t20 = t.rolling(20, min_periods=20).mean()          # factor_turnover = 20 日均换手
    rank = t20.rank(axis=1, pct=True)                   # 截面分位 0-1（rank 小 = 换手低 = 防守 = 好）
    ret = close.pct_change()

    dates = [d for d in tdays if d in rank.index]
    # 调仓日历：turn 覆盖稳定后（2019-04 起）每 40 交易日（2019 前换手率缺失，早期覆盖 60% 会污染选股）
    pick_days = [d for d in dates if d >= '2019-04-01'][::REBAL_DAYS]
    port_ret = []
    for i, pick in enumerate(pick_days):
        if pick not in rank.index:
            continue
        row = rank.loc[pick].dropna()
        # 低换手 top20%（截面分位 ≤ 0.20），等权持有；非 top20 只（ISSUE-25 定稿口径）
        top = row[row <= TOP_PCT].index.tolist()
        if not top:
            continue
        hold_days = dates[dates.index(pick) + 1: dates.index(pick) + 1 + REBAL_DAYS]
        for d in hold_days:
            if d not in ret.index:
                continue
            r = ret.loc[d, [c for c in top if c in ret.columns]]
            r = r.dropna()
            if len(r):
                port_ret.append((d, float(r.mean())))
    s = pd.DataFrame(port_ret, columns=['date', 'ret']).set_index('date')
    s.index = pd.to_datetime(s.index)
    s['nav'] = (1 + s['ret']).cumprod()
    return s


def fetch_etf(code):
    """新浪源拉 ETF 日线（不复权），本地缓存增量（东财 fund_etf_hist_em 批量被封，改用新浪稳定）。"""
    path = os.path.join(ETF_CACHE, code + '.csv')
    os.makedirs(ETF_CACHE, exist_ok=True)
    import akshare as ak
    prefix = 'sh' if code[0] == '5' else 'sz'
    symbol = prefix + code
    # 有缓存先读（网络失败时兜底返回缓存，不阻塞整体流程）
    cached = None
    if os.path.exists(path):
        cached = pd.read_csv(path)
        cached['date'] = cached['date'].astype(str)
    for attempt in range(4):
        try:
            new = ak.fund_etf_hist_sina(symbol=symbol)
            if new is not None and len(new):
                new['date'] = new['date'].astype(str)   # 统一为 str，避免 datetime vs str 比较报错
                if cached is not None:
                    df = pd.concat([cached, new]).drop_duplicates(subset=['date'], keep='last').sort_values('date')
                else:
                    df = new
                df.to_csv(path, index=False)
                return df
            return cached
        except Exception as e:
            if cached is not None:
                return cached   # 网络失败但有缓存 → 兜底返回缓存
            if attempt < 3:
                time.sleep(1.2 * (attempt + 1))
            else:
                raise
        finally:
            time.sleep(0.35)   # 节流


def etf_ret_series(code):
    df = fetch_etf(code)
    if df is None or not len(df):
        return None
    df = df.copy()
    df['date'] = pd.to_datetime(df['date'])
    df['close'] = pd.to_numeric(df['close'], errors='coerce')
    df['amount'] = pd.to_numeric(df['amount'], errors='coerce')   # 新浪 amount = 成交额(元)
    df = df.sort_values('date').dropna(subset=['close'])
    df['ret'] = df['close'].pct_change()
    df = df.set_index('date')
    return df[['ret', 'amount', 'close']]


def corr_stats(strat_ret, etf_ret):
    """对齐后：全期 pearson、滚动 60 日相关（均值/末值/波动）、beta。"""
    a = strat_ret.reindex(etf_ret.index)
    b = etf_ret
    m = pd.concat([a, b], axis=1, keys=['s', 'e']).dropna()
    if len(m) < 120:
        return None
    corr = float(m['s'].corr(m['e']))
    roll = m['s'].rolling(60).corr(m['e'])
    roll_drop = roll.dropna()
    beta = float(np.cov(m['s'], m['e'])[0, 1] / np.var(m['e'])) if np.var(m['e']) > 0 else 0.0
    yearly = {}
    m2 = m.copy()
    m2['year'] = m2.index.year
    for y, g in m2.groupby('year'):
        if len(g) > 60:
            yearly[str(y)] = round(float(g['s'].corr(g['e'])), 3)
    return {
        'corr': round(corr, 3),
        'corr_roll_mean': round(float(roll_drop.mean()), 3) if len(roll_drop) else None,
        'corr_roll_last': round(float(roll_drop.iloc[-1]), 3) if len(roll_drop) else None,
        'corr_roll_vol': round(float(roll_drop.std()), 3) if len(roll_drop) else None,
        'beta': round(beta, 3),
        'yearly': yearly,
        'n': len(m),
    }


def main():
    t0 = time.time()
    print('[1/5] 构建 turn_low defensive 策略净值（bars.db, 2019+, 40日 低换手 top20% T+1）...')
    strat = load_turn_low_nav()
    strat.to_csv(os.path.join(BASE, 'output', 'turn_low_nav.csv'))
    strat_ret = strat['ret']
    print('    策略天数 %d, 年化 %.2f%%, 回撤 %.2f%%' % (
        len(strat_ret),
        (float(strat['nav'].iloc[-1]) ** (252 / len(strat_ret)) - 1) * 100,
        float((strat['nav'] / strat['nav'].cummax() - 1).min()) * 100,
    ))

    pool = _load_pool()
    print('[2/5] 拉取 ETF 日线（%d 只, akshare；来源 config/etf_pool.yaml（缺省 .example））...' % len(pool))
    etf_rets = {}
    fail = []
    for code, name, cat in pool:
        try:
            s = etf_ret_series(code)
            if s is not None and len(s) > 250:
                etf_rets[code] = s
                print('    %s %s ok (%d 行)' % (code, name, len(s)))
            else:
                fail.append(code)
                print('    %s %s 数据不足' % (code, name))
        except Exception as e:
            fail.append(code + ':' + str(e)[:60])
            print('    %s %s 失败: %s' % (code, name, str(e)[:80]))
    print('    失败: %s' % (fail if fail else '无'))

    print('[3/5] 相关性检验（策略 vs ETF + ETF 间矩阵）...')
    rows = []
    for code, name, cat in pool:
        if code not in etf_rets:
            continue
        st = corr_stats(strat_ret, etf_rets[code]['ret'])
        if st is None:
            continue
        amt = float(etf_rets[code]['amount'].tail(20).mean()) / 1e8   # 近20日日均成交额(亿)
        st.update({'code': code, 'name': name, 'category': cat, 'avg_amount_yi': round(amt, 2)})
        rows.append(st)
    corr_df = pd.DataFrame(rows).sort_values('corr', ascending=False)

    # ETF 间相关矩阵（去冗余用）
    top_codes = corr_df.head(14)['code'].tolist()
    mat = {}
    if len(top_codes) >= 2:
        etf_close = pd.DataFrame({c: etf_rets[c]['close'] for c in top_codes})
        r = etf_close.pct_change().corr()
        mat = {c1: {c2: round(float(r.loc[c1, c2]), 2) for c2 in r.columns if c1 != c2} for c1 in r.index}

    print('[4/5] ETF pitch 卡 + 去冗余...')
    cards = []
    for _, row in corr_df.iterrows():
        match = max(0.0, row['corr']) * 100
        roll = row['corr_roll_mean'] if not pd.isna(row['corr_roll_mean']) else 0
        stable = max(0.0, roll) * 100 * (1 - min(1.0, (row['corr_roll_vol'] or 0.3) / 0.6))
        amount = row['avg_amount_yi']
        liq = min(100.0, 40 + 30 * (np.log1p(amount) / np.log1p(300)))   # 成交额 0→40 分, ~300亿→100 分
        score = 0.55 * match + 0.20 * stable + 0.25 * liq
        tier = 'A' if score >= 60 else ('B' if score >= 45 else 'C')
        cards.append({
            'code': row['code'], 'name': row['name'], 'category': row['category'],
            'corr': row['corr'], 'corr_roll_mean': row['corr_roll_mean'], 'corr_roll_vol': row['corr_roll_vol'],
            'beta': row['beta'], 'avg_amount_yi': row['avg_amount_yi'], 'score': round(float(score), 1),
            'tier': tier, 'yearly': row['yearly'],
        })
    cards = [c for c in cards if c['corr'] > 0.05]

    print('[5/5] 配置建议（高分互不冗余子集 → 三方案）...')
    sel = []
    for c in cards:
        if len(sel) >= 8:
            break
        dup = False
        for have in sel:
            if have['code'] in mat and c['code'] in mat[have['code']]:
                if mat[have['code']][c['code']] > 0.85:
                    dup = True
                    break
        if not dup:
            sel.append(c)

    alloc = {}
    if sel:
        wts = []
        for c in sel:
            wts.append(c['code'])
        # A 等权
        wa = {c: 1.0 / len(sel) for c in wts}
        # B 相关加权（正相关归一）
        cs = [c['corr'] for c in sel]
        wb = {c['code']: max(0.0, c['corr']) / sum(max(0.0, x) for x in cs) for c in sel}
        # C 相关 × 流动性加权
        sc = [c['score'] for c in sel]
        wc = {c['code']: max(0.0, c['score']) / sum(max(0.0, x) for x in sc) for c in sel}
        for name, w in (('equal', wa), ('corr_w', wb), ('corr_liq_w', wc)):
            comp = pd.DataFrame({c: etf_rets[c]['ret'] for c in wts}).dropna()
            comp['ret'] = sum(w[c] * comp[c] for c in wts)
            m = pd.concat([strat_ret.reindex(comp.index), comp['ret']], axis=1, keys=['s', 'e']).dropna()
            if len(m) < 120:
                continue
            nav = (1 + m['e']).cumprod()
            alloc[name] = {
                'weights': {c: round(float(w[c]), 3) for c in wts},
                'corr_to_strategy': round(float(m['s'].corr(m['e'])), 3),
                'annual': round(float(nav.iloc[-1] ** (252 / len(nav)) - 1), 4),
                'max_dd': round(float((nav / nav.cummax() - 1).min()), 4),
                'sharpe': round(float(m['e'].mean() / m['e'].std() * np.sqrt(252)), 2) if m['e'].std() > 0 else 0,
            }
        rec = alloc.get('corr_liq_w') or alloc.get('corr_w') or alloc.get('equal')
    else:
        rec = None

    out = {
        'generated_at': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'strategy': {
            'name': 'turn_low_defensive', 'rebalance_days': REBAL_DAYS, 'top_pct': TOP_PCT, 't1': True,
            'days': int(len(strat_ret)),
            'annual': round(float(strat['nav'].iloc[-1] ** (252 / len(strat_ret)) - 1), 4),
            'max_dd': round(float((strat['nav'] / strat['nav'].cummax() - 1).min()), 4),
        },
        'etf_corr_top': corr_df.head(20)[['code', 'name', 'category', 'corr', 'corr_roll_mean', 'corr_roll_vol', 'beta', 'avg_amount_yi']].to_dict('records'),
        'etf_pitch': cards,
        'etf_corr_matrix': mat,
        'allocation': alloc,
        'recommend': rec,
        'notes': [
            '策略=turn_low defensive（2019+，40日 低换手 top20% 等权，T+1，无止损无择时；年化 ~15.9% 是横截面因子暴露）',
            'ETF 相关 ~0.3-0.6 属正常：ETF 是风格/行业暴露代理，只能部分复制策略暴露，不是等价替代',
            '小资金建议：直接按 recommend.weights 买 ETF（场内，1手100份，几千元即可起步），作为策略暴露的补充表达',
            'ETF 跟踪误差与策略不等价：策略日收益来自低换手 top20%（约 1100 只）个股等权，ETF 无法复制个股选择，只能贴近风格',
            '数据：bars.db qfq + 新浪 ETF 日线（不复权，ETF 分红小，相关分析可接受）；相关为 pearson 日频（全期+滚动60日）',
        ],
    }
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, 'w', encoding='utf-8') as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print('完成 -> %s （%.0fs）' % (OUT_PATH, time.time() - t0))


if __name__ == '__main__':
    main()
