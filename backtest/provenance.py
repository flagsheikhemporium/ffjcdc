# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Deterministic fingerprints of the exact in-memory inputs used by a backtest."""
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

from data.config import load_config

BASE = Path(__file__).resolve().parent.parent


def _json_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str,
                                      separators=(',', ':')).encode()).hexdigest()


def frame_hash(frame):
    """Canonical numeric frames, including missingness, date and security ordering."""
    digest = hashlib.sha256()
    digest.update(json.dumps([list(map(str, frame.index)), list(map(str, frame.columns))],
                             separators=(',', ':')).encode())
    values = frame.to_numpy(dtype='<f8', copy=True)
    values[np.isnan(values)] = np.nan  # canonical NaN payload
    digest.update(values.tobytes(order='C'))
    return digest.hexdigest()


def build_provenance(panel, meta, *, market_caps=None, financials=None):
    inputs = {field: frame_hash(value) for field, value in sorted(panel.items())}
    if market_caps is not None:
        inputs['market_caps'] = frame_hash(market_caps)
    if financials is not None:
        inputs['financials'] = _json_hash(financials.to_dict(orient='records'))
    source_paths = ('backtest/core.py', 'backtest/bt_runner.py', 'backtest/bt_report.py',
                    'backtest/provenance.py', 'backtest/coverage.py', 'factors/factor_engine.py', 'data/cache.py',
                    'data/fetch_financial_pit.py', 'data/bar_quality.py')
    source_hashes = {name: hashlib.sha256((BASE / name).read_bytes()).hexdigest() for name in source_paths}
    effective = {'strategy': meta, 'backtest': load_config('backtest', strict=True)}
    if financials is not None:
        effective['financial_sources'] = load_config('financial_sources', strict=True)
    return {'model': 'ledger-v2', 'data_sha256': _json_hash(inputs), 'input_sha256': inputs,
            'model_sha256': _json_hash(source_hashes), 'source_sha256': source_hashes,
            'configuration_sha256': _json_hash(effective), 'effective_configuration': effective,
            'libraries': {'numpy': np.__version__, 'pandas': pd.__version__},
            'input_start': str(panel['close'].index[0])[:10],
            'input_end': str(panel['close'].index[-1])[:10],
            'input_securities': len(panel['close'].columns)}


def coverage_summary(panel, start, end, cache_dir=None):
    """Observed cache coverage, never claiming an external listing/calendar census."""
    close = panel['close'].loc[start:end]
    volume = panel['volume'].reindex_like(close)
    good = panel.get('tradable', close.gt(0) & volume.gt(0)).reindex_like(close).fillna(False)
    for field in ('open', 'high', 'low'):
        good &= panel[field].reindex_like(close).gt(0)
    good &= panel['high'].reindex_like(close).ge(panel['open'].reindex_like(close))
    good &= panel['low'].reindex_like(close).le(panel['open'].reindex_like(close))
    rows = []
    for year in close.index.astype(str).str[:4].unique():
        dates = close.index[close.index.astype(str).str[:4] == year]
        observed = close.loc[dates].notna()
        valid = good.loc[dates]
        count = valid.sum(axis=1)
        turn = panel['turn'].loc[dates].ge(0) & valid
        st_known = panel['is_st'].loc[dates].notna() & valid
        denominator = int(valid.to_numpy().sum())
        rows.append({'year': year, 'first_date': str(dates[0]), 'last_date': str(dates[-1]),
                     'observed_sessions': len(dates), 'observed_securities': int(observed.any().sum()),
                     'observed_rows': int(observed.to_numpy().sum()), 'tradable_rows': denominator,
                     'quarantined_rows': int(panel['quarantined'].loc[dates].fillna(False).to_numpy().sum()) if 'quarantined' in panel else 0,
                     'min_daily_tradable': int(count.min()), 'median_daily_tradable': float(count.median()),
                     'turn_coverage': float(turn.to_numpy().sum() / denominator) if denominator else 0,
                     'historical_st_coverage': float(st_known.to_numpy().sum() / denominator) if denominator else 0})
    from backtest.coverage import reference_coverage
    return {'by_year': rows, 'reference': reference_coverage(panel, start, end, cache_dir), 'limitations': [
        '交易日及证券数量为本地缓存观察值，尚未与历史交易所上市/退市全集逐日对账',
        '历史ST字段的非空率不等于历史ST真实性已验证；需对第三方原始来源复核',
        '日线涨跌停开盘保守拒单，未验证集合竞价成交、冲击、容量及退市回收价格',
    ]}
