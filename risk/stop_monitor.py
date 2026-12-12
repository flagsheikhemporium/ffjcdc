# free signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""Pool/holding stop alerts share the approval plan and executable rule checks."""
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
from risk.type_stop_rules import evaluate_stop_plan, latest_roe, resolve_stop_plan, settings
from strategy.decision_cards import latest_artifact, read_artifact

BARS_DB = str(CACHE_DIR / 'bars.db')
FIN_TS_DB = str(CACHE_DIR / 'finance_ts.db')


def _ro(db):
    return sqlite3.connect(Path(db).resolve().as_uri() + '?mode=ro', uri=True, timeout=3)


def _single_series(code):
    count = int(settings()['monitor']['lookback_bars'])
    with _ro(BARS_DB) as con:
        frame = pd.read_sql_query(
            "SELECT date,open,high,low,close,volume FROM daily_bar WHERE code=? AND adjust='qfq' "
            "ORDER BY date DESC LIMIT ?", con, params=(code, count))
    return frame.sort_values('date').reset_index(drop=True)


def _latest_roe(code, as_of=None):
    return latest_roe(code, as_of or datetime.now().date().isoformat())


def _check_one(entry, plan=None, *, ref_date=None):
    position = dict(entry)
    # A pool observation has a known entry close; a real holding requires its fill.
    if 'entry_price' not in position and position.get('monitor_source') != 'portfolio':
        position['entry_price'] = position.get('entry_close')
    if not position.get('stop_plan') and plan:
        position['stop_plan'] = plan
    selected = resolve_stop_plan(position)
    frame = _single_series(position.get('code'))
    reference = ref_date or datetime.now().date().isoformat()
    financial = _latest_roe(position.get('code'), reference) if any(
        row.get('detector') == 'roe_negative' for row in selected.get('logic_fail_rules', [])) else None
    result = evaluate_stop_plan(position, selected, frame, reference,
                                financial=financial, monitor=settings()['monitor'])
    metrics = result['metrics']
    metrics.update(last=metrics['cur_price'], entry_close=metrics['entry_price'],
                   age_days=metrics['hold_days'], dd_from_entry=metrics['drawdown'])
    statuses = {'triggered': 'TRIGGERED', 'watch': 'NEAR', 'normal': 'NORMAL', 'unavailable': 'UNAVAILABLE'}
    return {'code': position.get('code'), 'name': position.get('name', position.get('code')),
            'otype': selected.get('otype'), 'entry_date': position.get('entry_date'),
            'status': statuses[result['status']], 'alerts': result['signals'], 'checks': result['checks'],
            'metrics': metrics, 'plan': selected, 'monitor_source': position.get('monitor_source', 'pitch_track'),
            'assessment_complete': not any(row['status'] == 'unavailable' for row in result['checks'])}


def run():
    from strategy import portfolio
    selected = {}
    path = latest_artifact(BASE / 'logs', 'pitch_track_pool_*.json')
    if path is not None:
        pool = read_artifact(path)
        if not isinstance(pool, dict) or not isinstance(pool.get('entries', []), list):
            raise ValueError('远期池产物结构无效')
        for entry in pool.get('entries', []):
            if isinstance(entry, dict) and entry.get('code'):
                selected[entry['code']] = dict(entry, monitor_source='pitch_track')
    cfg = settings()['monitor']
    for position in portfolio._load().get('positions', []):
        if position.get('status') in cfg['position_statuses']:
            selected[position['code']] = dict(position, monitor_source='portfolio')
    results, errors = [], []
    for entry in selected.values():
        try:
            results.append(_check_one(entry))
        except Exception as exc:
            errors.append({'code': entry.get('code'), 'error': f'{type(exc).__name__}: {exc}'})
            results.append({'code': entry.get('code'), 'name': entry.get('name', entry.get('code')),
                            'otype': entry.get('otype'), 'status': 'UNAVAILABLE', 'metrics': {},
                            'alerts': [{'rule': '检测不可用', 'level': 'WARN', 'detail': str(exc), 'action': '人工复核'}]})
    out = {'ok': not errors, 'ts': datetime.now().isoformat(timespec='seconds'), 'monitored': len(results),
           'triggered': sum(row['status'] == 'TRIGGERED' for row in results),
           'near': sum(row['status'] == 'NEAR' for row in results),
           'unavailable': sum(row['status'] == 'UNAVAILABLE' for row in results),
           'entries': results, 'errors': errors}
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    output = BASE / 'logs' / f'stop_alerts_{stamp}.json'
    atomic_json(output, out)
    return output


if __name__ == '__main__':
    path = run()
    payload = read_artifact(path)
    print(json.dumps({'artifact': str(path), 'ok': payload['ok'], 'monitored': payload['monitored'],
                      'triggered': payload['triggered'], 'unavailable': payload['unavailable']}, ensure_ascii=False))
    raise SystemExit(0 if payload['ok'] else 1)
