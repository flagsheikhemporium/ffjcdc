"""Synthetic provider frames never copy another security's timestamp."""
from datetime import datetime, timedelta, timezone

import pandas as pd

from deck.services.market import _realtime_settings
from deck.services.realtime_worker import snapshot


def row(code, timestamp):
    return {'代码': code, '名称': 'synthetic', '最新价': 12, '涨跌幅': 1,
            '成交额': 100, '时间': timestamp}


def test_mixed_age_quotes_preserve_their_own_provider_dates():
    now = datetime.now(timezone.utc)
    current, previous = now.isoformat(), (now - timedelta(days=1)).isoformat()
    result = snapshot(pd.DataFrame([row('sh600001', current), row('sh600002', previous)]), _realtime_settings())
    assert not result['stale']
    fresh, old = result['quotes']['600001.SH'], result['quotes']['600002.SH']
    assert fresh['price_asof'] == current and not fresh['stale']
    assert old['price_asof'] == previous and old['stale']


def test_unknown_day_is_not_replaced_by_observation_date_or_another_quote():
    now = datetime.now(timezone.utc).isoformat()
    for time_only in [None, '10:00:00', '100000', 'malformed']:
        result = snapshot(pd.DataFrame([row('sh600001', now), row('sh600002', time_only)]), _realtime_settings())
        quote = result['quotes']['600002.SH']
        assert quote['price_asof'] is None and quote['stale']
        assert quote['observed_at']
