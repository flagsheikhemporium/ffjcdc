# free signals: https://194-242-56-10.sslip.io/m/gh
"""Synthetic backend contracts: no provider calls or production database writes."""
import copy
import io
import json
import socket
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from deck.services import market, monitoring, portfolios


def api_at(tmp_path, **kwargs):
    failures = []
    return SimpleNamespace(BASE=tmp_path, CACHE_DIR=tmp_path, _record_failure=lambda *args: failures.append(args),
                           failures=failures, **kwargs)


@pytest.mark.parametrize("stale", [True, False])
def test_stale_quotes_never_enter_live_valuation(tmp_path, monkeypatch, stale):
    from strategy import portfolio
    monkeypatch.setattr(portfolio, "_load", lambda: {"positions": [{"code": "SYNTH", "status": "holding", "entry_price": 100}]})
    monkeypatch.setattr(portfolios, "_latest_daily_quote", lambda *args: (90, "2025-01-02"))
    asof = datetime.now(timezone.utc).isoformat()
    realtime = {"ok": True, "market_open": True, "stale": stale, "quotes": {"SYNTH": {"price": 120,
                "price_asof": asof, "stale": False}},
                "snap_time": asof, "fetched_at": asof}
    result = portfolios.portfolio_pnl(api_at(tmp_path, live_realtime=lambda: realtime))
    row = result["rows"][0]
    assert row["last_price"] == (90 if stale else 120)
    assert row["price_src"] == ("daily" if stale else "realtime")
    assert row["price_asof"] == ("2025-01-02" if stale else realtime["snap_time"])
    assert row["price_stale"] is stale
    assert result["total_ret"] == (-0.1 if stale else 0.2)


def test_missing_or_nonfinite_price_keeps_total_unknown(tmp_path, monkeypatch):
    from strategy import portfolio
    monkeypatch.setattr(portfolio, "_load", lambda: {"positions": [{"code": "SYNTH", "status": "holding", "entry_price": 100}]})
    monkeypatch.setattr(portfolios, "_latest_daily_quote", lambda *args: (None, None))
    api = api_at(tmp_path, live_realtime=lambda: {"ok": True, "market_open": True, "quotes": {"SYNTH": {"price": float('inf')}}})
    result = portfolios.portfolio_pnl(api)
    assert result["rows"][0]["price_src"] == "unavailable"
    assert result["total_ret"] is None and result["total_value"] is None
    assert result["valuation_complete"] is False


@pytest.mark.parametrize('cost', [float('nan'), float('inf'), -100, 0, None, True, '100'])
def test_invalid_cost_never_silently_drops_a_holding_from_total(tmp_path, monkeypatch, cost):
    from strategy import portfolio
    monkeypatch.setattr(portfolio, '_load', lambda: {'positions': [
        {'code': 'A', 'status': 'holding', 'entry_price': 100, 'cost': cost},
        {'code': 'B', 'status': 'holding', 'entry_price': 100, 'cost': 100}]})
    monkeypatch.setattr(portfolios, '_latest_daily_quote', lambda *args: (120, '2025-01-02'))
    result = portfolios.portfolio_pnl(api_at(tmp_path, live_realtime=lambda: {'ok': False}))
    assert result['n_holdings'] == result['n_priced'] == 2
    assert not result['valuation_complete']
    assert result['total_value'] is result['total_ret'] is result['total_cost'] is None


@pytest.mark.parametrize('quote', [
    {'price': 120}, {'price': 120, 'stale': True, 'price_asof': '2025-01-01T10:00:00+08:00'},
    {'price': 120, 'stale': False, 'price_asof': None}])
def test_unverified_or_stale_individual_quote_uses_dated_daily_fallback(tmp_path, monkeypatch, quote):
    from strategy import portfolio
    monkeypatch.setattr(portfolio, '_load', lambda: {'positions': [
        {'code': 'SYNTH', 'status': 'holding', 'entry_price': 100}]})
    monkeypatch.setattr(portfolios, '_latest_daily_quote', lambda *args: (90, '2025-01-02'))
    result = portfolios.portfolio_pnl(api_at(tmp_path, live_realtime=lambda: {
        'ok': True, 'market_open': True, 'stale': False, 'snap_time': '2025-01-03T10:00:00+08:00',
        'quotes': {'SYNTH': quote}}))
    row = result['rows'][0]
    assert row['price_src'] == 'daily' and row['price_asof'] == '2025-01-02'
    assert row['last_price'] == 90 and result['total_ret'] == -.1


@pytest.mark.parametrize('age', [130, -30])
def test_individual_quote_age_is_rechecked_after_cache_aging(tmp_path, monkeypatch, age):
    from strategy import portfolio
    monkeypatch.setattr(portfolio, '_load', lambda: {'positions': [
        {'code': 'SYNTH', 'status': 'holding', 'entry_price': 100}]})
    monkeypatch.setattr(portfolios, '_latest_daily_quote', lambda *args: (90, '2025-01-02'))
    monkeypatch.setattr(market, '_realtime_settings', lambda: {
        'max_snapshot_age_seconds': 120, 'future_tolerance_seconds': 5})
    now = datetime.now(timezone.utc)
    result = portfolios.portfolio_pnl(api_at(tmp_path, live_realtime=lambda: {
        'ok': True, 'market_open': True, 'stale': False, 'source_age_seconds': 1,
        'quotes': {'SYNTH': {'price': 120, 'stale': False, 'price_asof': (now-timedelta(seconds=age)).isoformat()}}}))
    assert result['rows'][0]['price_src'] == 'daily'
    assert result['total_ret'] == -.1


def test_finite_individual_values_cannot_overflow_into_a_complete_total(tmp_path, monkeypatch):
    from strategy import portfolio
    monkeypatch.setattr(portfolio, '_load', lambda: {'positions': [
        {'code': code, 'status': 'holding', 'entry_price': 100, 'cost': 1e308} for code in ['A', 'B']]})
    monkeypatch.setattr(portfolios, '_latest_daily_quote', lambda *args: (120, '2025-01-02'))
    result = portfolios.portfolio_pnl(api_at(tmp_path, live_realtime=lambda: {'ok': False}))
    assert not result['valuation_complete']
    assert result['total_value'] is result['total_ret'] is result['total_cost'] is None


def test_daily_source_date_is_preserved_without_writes(tmp_path):
    db = tmp_path / "bars.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE daily_bar(code TEXT,date TEXT,close REAL)")
        conn.execute("INSERT INTO daily_bar VALUES('SYNTH','2025-01-02',90)")
    before = db.read_bytes()
    assert portfolios._latest_daily_quote(api_at(tmp_path), 'SYNTH') == (90, '2025-01-02')
    assert db.read_bytes() == before


def test_pending_uses_latest_undo_and_long_first_dedup(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "deck_decisions.json").write_text(json.dumps([
        {"code": "synth", "action": "buy"}, {"code": "SYNTH", "action": "undo"},
        {"code": "SKIP", "action": "drop"}]))
    (logs / "pitch_v2.json").write_text(json.dumps({"pitch": [{"code": "SYNTH", "score": 10}, {"code": "SKIP"}]}))
    (logs / "tech_pitch.json").write_text(json.dumps({"entries": [{"code": "SYNTH", "score": 2}, {"code": "TECH"}]}))
    api = api_at(tmp_path, _read_path=lambda path: json.loads(path.read_text()))
    result = portfolios.live_actions(api)
    assert result["pending_available"]
    assert [row["code"] for row in result["pending"]] == ['SYNTH', 'TECH']
    assert result["pending"][0]["score"] == 10
    (logs / "deck_decisions.json").write_text('{')
    degraded = portfolios.live_actions(api)
    assert not degraded["pending_available"] and degraded["pending"] == []


def test_funnel_and_actions_share_pending_state_and_unknowns(tmp_path):
    from data.artifacts import latest_artifact
    logs = tmp_path / 'logs'
    logs.mkdir()
    (logs / 'deck_decisions.json').write_text(json.dumps([
        {'code': 'SYNTH', 'action': 'buy'}, {'code': 'SYNTH', 'action': 'undo'},
        {'code': 'SKIP', 'action': 'drop'}]))
    (logs / 'pitch_v2.json').write_text(json.dumps({'pitch': [{'code': 'SYNTH'}, {'code': 'SKIP'}]}))
    (logs / 'tech_pitch.json').write_text(json.dumps({'entries': [{'code': 'SYNTH'}, {'code': 'TECH'}]}))
    api = api_at(tmp_path, _read_path=lambda path: json.loads(path.read_text()),
                 _latest_file=lambda pattern, sub: latest_artifact(tmp_path / sub, pattern))
    def pending(result):
        return next(row['n'] for row in result['funnel'] if row['name'] == '待审批')
    funnel = portfolios.live_funnel(api)
    assert funnel['pending_available'] and pending(funnel) == portfolios.live_actions(api)['n_pending'] == 2
    (logs / 'deck_decisions.json').write_text('{')
    funnel = portfolios.live_funnel(api)
    assert not funnel['pending_available'] and pending(funnel) is None


def test_realtime_singleflight_and_copy_isolation(tmp_path, monkeypatch):
    release, started = threading.Event(), threading.Event()
    calls = []
    def fetch(*args):
        calls.append(1)
        started.set()
        assert release.wait(2)
        return {"ok": True, "quotes": {"SYNTH": {"price": 12}}}
    monkeypatch.setattr(market, '_fetch_realtime', fetch)
    api = api_at(tmp_path, _rt_cache={"data": None, "ts": 0}, _is_market_open=lambda: True)
    market.live_realtime(api)
    assert started.wait(1)
    with ThreadPoolExecutor(max_workers=8) as executor:
        responses = list(executor.map(lambda _: market.live_realtime(api), range(30)))
    assert len(calls) == 1 and all(row['refreshing'] for row in responses)
    release.set()
    deadline = time.time() + 2
    while api._rt_cache.get('refreshing') and time.time() < deadline:
        time.sleep(.005)
    result = market.live_realtime(api)
    assert result['ok'] and not result['stale']
    result['quotes']['SYNTH']['price'] = 999
    assert api._rt_cache['data']['quotes']['SYNTH']['price'] == 12


def test_realtime_failure_backoff_and_closed_market(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(market, '_fetch_realtime', lambda *args: calls.append(1) or (_ for _ in ()).throw(TimeoutError('synthetic')))
    api = api_at(tmp_path, _rt_cache={"data": {"ok": True, "quotes": {"SYNTH": {"price": 12}}}, "ts": 0}, _is_market_open=lambda: True)
    original_timeout = socket.getdefaulttimeout()
    market._refresh_realtime(api, market._realtime_settings())
    for _ in range(10):
        result = market.live_realtime(api)
        assert result['stale'] and result['retry_after_seconds'] > 0
    assert len(calls) == 1 and socket.getdefaulttimeout() == original_timeout
    api._is_market_open = lambda: False
    api._rt_cache['retry_at'] = 0
    market.live_realtime(api)
    assert len(calls) == 1


def test_realtime_subprocess_deadline_kills_worker(tmp_path, monkeypatch):
    import subprocess
    signals = []
    class Process:
        pid = 12345
        def communicate(self, timeout=None):
            if timeout is not None:
                raise subprocess.TimeoutExpired('synthetic', timeout)
            return b'', None
    monkeypatch.setattr(subprocess, 'Popen', lambda *args, **kwargs: Process())
    monkeypatch.setattr(market.os, 'killpg', lambda *args: signals.append(args))
    with pytest.raises(TimeoutError):
        market._fetch_realtime(api_at(tmp_path), {'timeout_seconds': .01})
    assert signals and signals[0][0] == 12345


def test_health_uses_supplied_port_and_cache_separates_servers(tmp_path, monkeypatch):
    visited = []
    def probe(api, path, port):
        visited.append((path, port))
        return {'path': path, 'ok': True, 'status': 200, 'ms': 1}
    monkeypatch.setattr(monitoring, '_probe_one', probe)
    api = api_at(tmp_path, _ep_cache={'data': None, 'ts': 0}, _ENDPOINTS=['/api/synthetic'],
                 **{name: lambda: {} for name in ('live_portal_dash', 'live_chain', 'live_alerts', 'live_calendar', 'live_realtime')})
    assert monitoring.live_endpoints(api, 9123)['port'] == 9123
    monitoring.live_endpoints(api, 9123)
    assert len(visited) == 1
    assert monitoring.live_endpoints(api, 9124)['port'] == 9124
    assert visited == [('/api/synthetic', 9123), ('/api/synthetic', 9124)]


def test_provider_old_timestamp_stays_stale_even_after_fresh_fetch(tmp_path):
    import pandas as pd
    from deck.services.realtime_worker import snapshot
    cfg = market._realtime_settings()
    frame = pd.DataFrame([{'代码': 'sh600001', '名称': 'synthetic', '最新价': 12,
                           '涨跌幅': 1, '成交额': 100, '时间': '2020-01-01 10:00:00'}])
    data = snapshot(frame, cfg)
    assert data['stale'] and data['timestamp_basis'] == 'provider'
    assert data['quotes']['600001.SH']['price_asof'].startswith('2020-01-01')
    api = api_at(tmp_path, _rt_cache={'ts': time.time(), 'data': data}, _is_market_open=lambda: True)
    assert market.live_realtime(api)['stale']


def test_provider_unknown_source_time_is_not_fabricated():
    import pandas as pd
    from deck.services.realtime_worker import snapshot
    data = snapshot(pd.DataFrame([{'代码': 'sz000001', '名称': 'synthetic', '最新价': 12,
                                   '涨跌幅': 1, '成交额': 100}]), market._realtime_settings())
    assert data['timestamp_basis'] == 'observed_only'
    assert data['quotes']['000001.SZ']['price_asof'] is None
    assert data['quotes']['000001.SZ']['observed_at'] == data['fetched_at']


def test_provider_age_continues_advancing_inside_cache_ttl(tmp_path):
    data = {'ok': True, 'quotes': {'SYNTH': {'price': 12}}, 'source_age_seconds': 119}
    api = api_at(tmp_path, _rt_cache={'ts': time.time()-2, 'data': data}, _is_market_open=lambda: True)
    result = market.live_realtime(api)
    assert result['stale'] and result['source_age_seconds'] >= 121
    assert data['source_age_seconds'] == 119


def test_unparseable_provider_time_is_not_live_evidence():
    import pandas as pd
    from deck.services.realtime_worker import snapshot
    data = snapshot(pd.DataFrame([{'代码': 'sz000001', '名称': 'synthetic', '最新价': 12,
                                   '涨跌幅': 1, '成交额': 100, '时间': 'unverified'}]), market._realtime_settings())
    assert data['stale'] and data['timestamp_basis'] == 'unverified_provider'
