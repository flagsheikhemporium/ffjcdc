"""元数据可按生效日延续；报价日期和缺值必须来自原始行情。"""
import json

import numpy as np
import pytest

from data import fetcher_sina as source


def setup_source(monkeypatch, rows, factors, shares):
    monkeypatch.setattr(source, '_decode_history', lambda text: rows)
    def text(url, timeout):
        if 'qfq.js' in url:
            return json.dumps(factors)
        if 'getAmountBySymbol' in url:
            return json.dumps(shares)
        return 'history'
    monkeypatch.setattr(source, '_text', text)
    monkeypatch.setattr(source, '_object', json.loads)
    import sys
    from types import SimpleNamespace
    monkeypatch.setitem(sys.modules, 'akshare.utils', SimpleNamespace(demjson=SimpleNamespace(decode=json.loads)))


def test_factor_and_share_event_dates_do_not_create_or_fill_quotes(monkeypatch):
    rows = [dict(date='2026-10-26', open=10, high=11, low=9, close=10, volume=100, amount=1000),
            dict(date='2026-10-28', open=None, high=22, low=18, close=20, volume=200, amount=4000),
            dict(date='2026-10-29', open=20, high=22, low=18, close=20, volume=200, amount=4000)]
    setup_source(monkeypatch, rows, {'total': 2, 'data': [{'d': '2026-10-01', 'f': 2}, {'d': '2026-10-27', 'f': 1}]},
                 [{'date': '2026-10-01', 'amount': 1}, {'date': '2026-10-27', 'amount': 2}])
    result = source.fetch_daily('sh600001', '2026-10-01', '2026-11-02')
    assert result.date.tolist() == ['2026-10-26', '2026-10-28', '2026-10-29']
    assert result.close.tolist() == [5, 20, 20]
    assert np.isnan(result.open.iloc[1])
    assert result.volume.tolist() == [100, 200, 200]
    assert result.turnover.tolist() == [.01, .01, .01]


def test_explicit_no_adjustment_and_unknown_float_shares(monkeypatch):
    setup_source(monkeypatch, [dict(date='2026-11-02', open=10, high=11, low=9, close=10,
                                   volume=100, amount=1000)], {'total': 0, 'data': []}, [])
    result = source.fetch_daily('sh689009', '2026-11-02', '2026-11-02')
    assert result.close.tolist() == [10]
    assert result.turnover.isna().all()


def test_conflicting_share_event_stays_unknown_until_next_unambiguous_event(monkeypatch):
    import pandas as pd
    frame = pd.DataFrame({'date': pd.to_datetime(['2026-10-26', '2026-10-27', '2026-10-28'])})
    result = source._asof(frame, [['2026-10-26', 1], ['2026-10-26', 2], ['2026-10-28', 3]], 'outstanding_share')
    assert result.outstanding_share.isna().tolist() == [True, True, False]
    assert result.outstanding_share.iloc[2] == 3


@pytest.mark.parametrize('factors', [
    {'total': 1, 'data': []},
    {'total': 2, 'data': [['2026-01-01', 1]]},
    {'total': 1, 'data': [['2026-11-03', 1]]},
    {'total': 1, 'data': [['2026-01-01', 0]]},
])
def test_incomplete_or_invalid_factors_are_rejected(monkeypatch, factors):
    setup_source(monkeypatch, [dict(date='2026-11-02', open=10, high=11, low=9, close=10,
                                   volume=100, amount=1000)], factors, [])
    with pytest.raises(ValueError):
        source.fetch_daily('sh600001', '2026-11-02', '2026-11-02')
