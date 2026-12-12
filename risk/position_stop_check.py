# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""Read-only holding stop checks using the persisted approval plan first.

Rules and demonstration positions come from portfolio YAML; outputs are signal
artifacts only. Missing fills/OHLC are explicit unavailable checks, never prices.
"""
import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd

BASE = Path(__file__).resolve().parent.parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from data.cache import CACHE_DIR
from data.pipeline_runtime import atomic_json
from risk.type_stop_rules import atr, evaluate_stop_plan, latest_roe, resolve_stop_plan, settings
from strategy.decision_cards import latest_artifact, latest_decisions, read_artifact

BARS_DB = str(CACHE_DIR / 'bars.db')
PORTFOLIO = BASE / 'logs/portfolio.json'
OUT_DIR = BASE / 'logs'


def _latest_bars(code, n=None):
    n = int(settings()['monitor']['lookback_bars']) if n is None else int(n)
    with sqlite3.connect(Path(BARS_DB).resolve().as_uri() + '?mode=ro', uri=True, timeout=3) as con:
        frame = pd.read_sql_query(
            "SELECT date,open,high,low,close,volume FROM daily_bar "
            "WHERE code=? AND adjust='qfq' ORDER BY date DESC LIMIT ?", con, params=(code, n))
    return frame.sort_values('date').reset_index(drop=True)


def _lookup_otype(code):
    """Use current approval state; never replay an older buy behind drop/undo."""
    decision = latest_decisions(BASE).get(str(code).upper()) or {}
    if decision.get('action') == 'buy' and (decision.get('otype') or decision.get('stop_plan')):
        return {**decision, 'src': 'latest_decisions'}
    path = latest_artifact(BASE / 'logs', 'pitch_v2_*.json', 'pitch_v2.json')
    if path is not None:
        payload = read_artifact(path)
        if not isinstance(payload, dict) or not isinstance(payload.get('pitch', []), list):
            raise ValueError('最新Pitch产物结构无效')
        for item in payload.get('pitch', []):
            if isinstance(item, dict) and item.get('code') == code:
                return {**item, 'src': path.name}
    return {}


def _fill_entry_price(pos, bars=None):
    """Compatibility entry point: a missing fill remains missing."""
    from risk.type_stop_rules import _number
    return _number(pos.get('entry_price'), positive=True)


def _atr(frame, n=14):
    return atr(frame, n)


def check_position(pos, ref_date):
    position = dict(pos)
    src = 'portfolio'
    # An existing plan is authoritative even when its position type is missing.
    if not position.get('stop_plan') and not position.get('otype'):
        info = _lookup_otype(position.get('code'))
        for key in ('otype', 'score', 'stop_plan'):
            if key in info:
                position[key] = info[key]
        src = info.get('src', 'configured_legacy_fallback')
    plan = resolve_stop_plan(position)
    bars = _latest_bars(position.get('code'))
    financial = latest_roe(position.get('code'), ref_date) if any(
        row.get('detector') == 'roe_negative' for row in plan.get('logic_fail_rules', [])) else None
    result = evaluate_stop_plan(position, plan, bars, ref_date, financial=financial,
                                monitor=settings()['monitor'])
    return {**result, **result['metrics'], 'code': position.get('code'),
            'otype': plan.get('otype') or position.get('otype') or 'unknown',
            'name': position.get('name', position.get('code')), 'src': src, 'ref_date': ref_date,
            'assessment_complete': not any(row['status'] == 'unavailable' for row in result['checks'])}


def run(demo=False):
    from strategy import portfolio
    ref_date = datetime.now().strftime('%Y-%m-%d')
    cfg = settings()['monitor']
    positions = cfg.get('demo_positions', []) if demo else [
        row for row in portfolio._load().get('positions', []) if row.get('status') in cfg['position_statuses']]
    results, errors = [], []
    for position in positions:
        try:
            results.append(check_position(position, ref_date))
        except Exception as exc:
            errors.append({'code': position.get('code'), 'error': f'{type(exc).__name__}: {exc}'})
    out = {'ok': not errors, 'generated_at': datetime.now().isoformat(timespec='seconds'),
           'ref_date': ref_date, 'mode': 'demo' if demo else 'live', 'n_positions': len(positions),
           'results': results, 'errors': errors,
           'n_unavailable': sum(not row['assessment_complete'] for row in results)}
    path = OUT_DIR / f"stop_signals_{datetime.now():%Y%m%d_%H%M%S_%f}.json"
    atomic_json(path, out)
    print(json.dumps({'artifact': str(path), 'ok': out['ok'], 'n_positions': len(positions),
                      'n_unavailable': out['n_unavailable'], 'errors': errors}, ensure_ascii=False))
    return out


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--demo', action='store_true')
    raise SystemExit(0 if run(demo=parser.parse_args().demo)['ok'] else 1)
