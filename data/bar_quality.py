# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""报价的成交语义；保留供应商原始停牌记录，不将零报价改成可成交价格。"""

# 只有昨收、收盘、涨跌幅和零成交相互印证时才认定为停牌占位。
# 全零 close/-100% 等不能确认的记录仍交给审计，不做“修复”猜测。
SUSPENSION_SQL = """(
    volume=0 AND amount=0 AND preclose>0 AND close=preclose AND pct_chg=0
    AND (preclose-preclose)=0 AND (close-close)=0
    AND ((open=0 AND high=0 AND low=0)
         OR (open=close AND high=close AND low=close))
)"""

INVALID_OHLC_SQL = """(
    high < max(open,close) OR low > min(open,close) OR high < low
    OR open<=0 OR high<=0 OR low<=0 OR close<=0
    OR open IS NULL OR high IS NULL OR low IS NULL OR close IS NULL
    OR (open-open) IS NULL OR (high-high) IS NULL OR (low-low) IS NULL OR (close-close) IS NULL
)"""


def _numeric(bars, columns):
    import pandas as pd
    missing = set(columns) - set(bars.columns)
    if missing:
        raise ValueError(f"报价质量核验缺少字段: {sorted(missing)}")
    return bars.loc[:, list(columns)].apply(pd.to_numeric, errors="coerce")


def confirmed_suspension_mask(bars):
    """逐行互证的停牌占位；与 SUSPENSION_SQL 一致，不改变任何原始报价。"""
    import numpy as np
    values = _numeric(bars, ("open", "high", "low", "close", "preclose", "volume", "amount", "pct_chg"))
    o, h, lo, c, p = (values[column] for column in ("open", "high", "low", "close", "preclose"))
    placeholders = (o.eq(0) & h.eq(0) & lo.eq(0)) | (o.eq(c) & h.eq(c) & lo.eq(c))
    return (values.volume.eq(0) & values.amount.eq(0) & p.gt(0) & c.eq(p) &
            values.pct_chg.eq(0) & np.isfinite(p) & np.isfinite(c) & placeholders).fillna(False)


def invalid_ohlc_mask(bars, *, exclude_confirmed_suspensions=True):
    """策略/因子可直接隔离异常行；确认停牌可与异常分开统计，但仍不可成交。

    允许缺失停牌核验字段时仅做OHLC严格检查；绝不因字段缺失猜测停牌。
    """
    import numpy as np
    values = _numeric(bars, ("open", "high", "low", "close"))
    o, h, lo, c = (values[column] for column in ("open", "high", "low", "close"))
    invalid = (~np.isfinite(values).all(axis=1) | values.le(0).any(axis=1) |
               h.lt(o) | h.lt(c) | lo.gt(o) | lo.gt(c) | h.lt(lo))
    suspension_fields = {"preclose", "volume", "amount", "pct_chg"}
    if exclude_confirmed_suspensions and suspension_fields.issubset(bars.columns):
        invalid &= ~confirmed_suspension_mask(bars)
    return invalid.fillna(True)


def tradable_bar_mask(bars):
    """正数、有限OHLC与正成交量才是候选成交报价；不能用停牌估值替代成交价。

    日线符合该条件仍不保证涨跌停排队可成交；执行引擎继续做边界过滤。
    """
    import numpy as np
    volume = _numeric(bars, ("volume",)).volume
    return (~invalid_ohlc_mask(bars, exclude_confirmed_suspensions=False) &
            np.isfinite(volume) & volume.gt(0)).fillna(False)
