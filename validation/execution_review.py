# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Read-only, resumable execution reviews using the shared backtest ledger.

These are modeled signal replays, not broker fills or opportunity-type win rates.
The benchmark is a deterministic sample of the *signal day's* available cache.
Only aggregate returns and execution diagnostics are persisted; raw quotes stay
in DailyCache. Artifacts belong in ignored, private output/ directories.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import time

import numpy as np
import pandas as pd

from backtest.core import period_backtest
from data.cache import DailyCache
from data.config import BASE, load_config, resolve_cache_dir


FIELDS = ('open', 'high', 'low', 'close', 'preclose', 'volume', 'is_st')
MODEL_VERSION = 'execution-review-v1'
SCOPE_NOTE = ('模型信号回放，非真实成交；同期市场参考不是机会类型历史胜率，'
              '不得据此自动降权。入池时点来源尚未独立认证。')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     allow_nan=False).encode()).hexdigest()


def file_digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def settings(base=BASE):
    base = Path(base)
    cfg = load_config('execution_review', strict=True, config_dir=base / 'config')
    bt = load_config('backtest', strict=True, config_dir=base / 'config')
    horizons = cfg.get('horizons_sessions')
    if not isinstance(horizons, list) or not horizons or any(
            isinstance(n, bool) or not isinstance(n, int) or n < 1 for n in horizons) or len(set(horizons)) != len(horizons):
        raise ValueError('horizons_sessions must contain positive integers')
    if cfg.get('return_basis') != 'next_open_to_exit_open_net_cash' or cfg.get('cash_interest_rate') != 0:
        raise ValueError('unsupported return basis / cash interest model')
    if cfg.get('adjust') != 'qfq':
        raise ValueError('execution review requires the shared qfq ledger basis')
    retry = cfg['max_exit_retry_sessions']
    if isinstance(retry, bool) or not isinstance(retry, int) or retry < 0:
        raise ValueError('exit retry budget cannot be negative')
    for name in ('paired_samples_per_date', 'history_samples_per_date'):
        value = cfg['benchmark'][name]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError('benchmark sample budget must be positive')
    for name in ('budget_seconds', 'max_jobs_per_run', 'checkpoint_every', 'api_sample_limit'):
        value = cfg['runtime'][name]
        if (isinstance(value, bool) or not isinstance(value, (int, float)) or
                not math.isfinite(value) or value <= 0 or
                (name != 'budget_seconds' and not isinstance(value, int))):
            raise ValueError('runtime budgets must be positive')
    if cfg['benchmark']['require_signal_st'] != 0:
        raise ValueError('market reference requires a known non-ST signal-day status')
    output = (base / cfg['output_dir']).resolve()
    if not output.is_relative_to((base / 'output').resolve()):
        raise ValueError('execution review artifacts must remain in private output/')
    # Fingerprint actual executable rules as well as cost/holding configuration.
    fingerprint = digest({'model': MODEL_VERSION, 'settings': cfg,
                          'execution': bt['execution'], 'limits': bt['price_limits'],
                          'ledger_sha256': file_digest(Path(__file__).parents[1] / 'backtest/core.py'),
                          'review_sha256': file_digest(__file__)})
    return cfg, bt, output, fingerprint


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')
    temporary.replace(path)


def replay(frame, sessions, signal_date, code, horizon, *, retry_sessions, min_history):
    """Single all-cash decision, with the same execution rules as period_backtest.

    A refused entry remains cash (0 decision return), not a removed sample. An
    unliquidated exit or missing valuation remains explicit and has no completed
    return. Planned exits are resubmitted until filled or the retry budget ends.
    """
    sessions = sorted(set(str(day)[:10] for day in sessions))
    result = {'code': code, 'signal_date': signal_date, 'horizon_sessions': horizon,
              'net_return': None, 'status': 'missing_signal_session', 'execution': {}}
    if signal_date not in sessions:
        return result
    signal_pos = sessions.index(signal_date)
    if signal_pos + 1 >= len(sessions):
        result['status'] = 'entry_not_due'
        return result
    buy_pos, planned_pos = signal_pos + 1, signal_pos + 1 + horizon
    end_pos = min(planned_pos + retry_sessions, len(sessions) - 1)
    dates = sessions[:end_pos + 1]
    if frame is None or frame.empty:
        result['status'] = 'missing_bars'
        return result
    prices = frame.copy()
    prices['date'] = prices['date'].astype(str).str[:10]
    if prices['date'].duplicated().any():
        result['status'] = 'duplicate_quote_date'
        return result
    prices = prices.set_index('date').reindex(dates)
    prices = prices.reindex(columns=FIELDS).apply(pd.to_numeric, errors='coerce')
    result.update({'entry_date': sessions[buy_pos],
                   'planned_exit_date': sessions[planned_pos] if planned_pos < len(sessions) else None,
                   'evaluation_date': dates[-1],
                   'quote_input_sha256': digest(prices.replace([np.inf, -np.inf], np.nan).replace({np.nan: None}).to_dict('split'))})
    history_close = prices.loc[:signal_date, 'close']
    history = history_close.gt(0) & np.isfinite(history_close)
    if history.sum() < min_history or not history.iloc[-1]:
        result['status'] = 'insufficient_signal_history'
        return result
    # Trimming only leading warmup leaves the ledger's listing-age requirement intact.
    start = history[history].index[-min_history]
    prices = prices.loc[start:]
    index = pd.Index(prices.index)
    targets = pd.DataFrame(np.nan, index=index, columns=[code])
    targets.loc[signal_date, code] = 1.
    signal_dates = [signal_date]
    # A zero target scheduled at close produces an exit on the next open.
    for pos in range(planned_pos - 1, end_pos):
        targets.loc[sessions[pos], code] = 0.
        signal_dates.append(sessions[pos])
    panels = {name: prices[[name]].rename(columns={name: code}) for name in FIELDS}
    returns = period_backtest(
        panels['close'], panels['open'], panels['high'], targets, 1,
        lows=panels['low'], volumes=panels['volume'], precloses=panels['preclose'],
        is_st=panels['is_st'], target_weights=targets, signal_dates=signal_dates)
    execution = returns.attrs['execution']
    result['execution'] = execution
    fills = execution['fills']
    validation_end = (buy_pos + execution['active_sessions'] if fills == 2 else
                      buy_pos if fills == 0 else end_pos)
    relevant_st = prices.loc[sessions[buy_pos]:sessions[validation_end], 'is_st']
    result['unverified_st_sessions'] = int((~relevant_st.isin([0, 1])).sum())
    if result['unverified_st_sessions']:
        result['status'] = 'unverified_st_metadata'
    elif execution['violations'] or execution['missing_valuation_sessions'] or returns.isna().any():
        result['status'] = 'unverified_valuation'
    elif fills == 0:
        result.update(status='entry_rejected', net_return=0.)
    elif fills == 1:
        result['status'] = 'exit_not_due' if planned_pos >= len(sessions) else 'exit_pending'
    elif fills == 2:
        actual_exit_pos = buy_pos + execution['active_sessions']
        result.update(status='completed', net_return=float((1 + returns).prod() - 1),
                      exit_date=sessions[actual_exit_pos],
                      holding_sessions=execution['active_sessions'],
                      exit_delayed_sessions=actual_exit_pos - planned_pos)
    else:
        result['status'] = 'unexpected_fill_count'
    return result


def candidate_codes(cache, signal_date, warmup_start, min_history, adjust, seed, count,
                    calendar_markets=None, deadline=None):
    """Cache metadata selection, based exclusively on rows <= the signal date.

    DailyCache owns the read-only connection; price panels themselves are always
    obtained via get_daily_batch. This is not an independent historical census.
    """
    with cache._conn() as conn:
        if deadline is not None:
            remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
            conn.execute(f'PRAGMA busy_timeout={remaining_ms}')
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 10000)
        candidates = [row[0] for row in conn.execute(
            'SELECT d.code FROM daily_bar d WHERE d.adjust=? AND d.date=? '
            'AND d.is_st=0 AND d.close>0 AND (SELECT COUNT(*) FROM daily_bar h '
            'WHERE h.code=d.code AND h.adjust=d.adjust AND h.date>=? AND h.date<=? AND h.close>0)>=?',
            (adjust, signal_date, warmup_start, signal_date, min_history))]
    candidates = [code for code in candidates if re.fullmatch(r'\d{6}\.(SH|SZ|BJ)', code)]
    if calendar_markets is not None:
        candidates = [code for code in candidates if code.split('.')[-1] in calendar_markets]
    selected = sorted(candidates, key=lambda code: digest([seed, signal_date, code]))[:count]
    return selected, len(candidates)


def _stats(samples):
    values = [sample['net_return'] for sample in samples if sample.get('net_return') is not None]
    counts = Counter(sample['status'] for sample in samples)
    return {'n_decisions': len(samples), 'n_resolved': len(values),
            'n_completed': counts['completed'], 'n_rejected': counts['entry_rejected'],
            'n_pending': len(samples) - len(values), 'statuses': dict(counts),
            'n_delayed_exits': sum((s.get('exit_delayed_sessions') or 0) > 0 for s in samples),
            'net_mean_pct': float(np.mean(values) * 100) if values else None,
            'win_rate': float(np.mean(np.asarray(values) > 0)) if values else None}


def summarize(state):
    records = list(state['results'].values())
    paired = defaultdict(list)
    for item in records:
        if item['kind'] == 'paired_market':
            paired[(item['signal_date'], item['horizon_sessions'])].append(item)
    groups = defaultdict(list)
    for item in records:
        if item['kind'] == 'actual':
            groups[(item['otype'], item['horizon_sessions'])].append(item)
    rows = []
    for (otype, horizon), samples in sorted(groups.items()):
        actual = _stats(samples)
        reference = [s for date in sorted({s['signal_date'] for s in samples})
                     for s in paired[(date, horizon)]]
        market = _stats(reference)
        # Equal weight each actual signal decision's contemporaneous market cohort.
        baselines = []
        complete = actual['n_pending'] == 0
        for sample in samples:
            cohort = paired[(sample['signal_date'], horizon)]
            stats = _stats(cohort)
            expected = state['cohorts'].get(sample['signal_date'], {}).get('paired_market', 0)
            if not cohort or len(cohort) != expected or stats['n_pending']:
                complete = False
            elif sample.get('net_return') is not None:
                baselines.append(stats['net_mean_pct'])
        comparable = bool(complete and len(baselines) == len(samples) and state['status'] == 'complete')
        paired_mean = float(np.mean(baselines)) if baselines and comparable else None
        rows.append({'otype': otype, 'horizon_sessions': horizon, **actual,
                     'actual_net_mean_pct': actual['net_mean_pct'],
                     'paired_market': market, 'paired_market_mean_pct': paired_mean,
                     'excess_mean_pct': actual['net_mean_pct'] - paired_mean if comparable else None,
                     'comparable': comparable,
                     'comparison_status': 'same_policy_market_reference' if comparable else 'incomplete_cohort',
                     'action': '观察', 'type_winrate_comparable': False})
    history_rows = []
    for horizon in state['config']['horizons_sessions']:
        history = [s for s in records if s['kind'] == 'historical_market' and s['horizon_sessions'] == horizon]
        planned_dates = [item['day'] for item in state.get('cohort_requests', [])
                         if item['kind'] == 'historical_market']
        covered_dates = [day for day, cohort in state['cohorts'].items() if cohort.get('historical_market', 0)]
        history_rows.append({'horizon_sessions': horizon, **_stats(history),
                             'scope': 'cached_signal_day_market_reference', 'type_winrate_comparable': False,
                             'first_signal_date': min(covered_dates) if covered_dates else None,
                             'last_signal_date': max(covered_dates) if covered_dates else None,
                             'n_signal_dates': len(planned_dates), 'n_available_dates': len(covered_dates),
                             'complete_date_coverage': bool(planned_dates) and len(covered_dates) == len(planned_dates)})
    return {'available': state['status'] == 'complete', 'status': state['status'],
            'generated_at': state['updated_at'], 'model': MODEL_VERSION,
            'ledger': 'ledger-v2', 'fingerprint': state['fingerprint'],
            'return_basis': state['config']['return_basis'],
            'holding_definition': state['config']['holding_definition'],
            'exit_policy': state['config']['exit_policy'],
            'max_exit_retry_sessions': state['config']['max_exit_retry_sessions'],
            'cost_model': state['cost_model'], 'verdict': '观察', 'scope_note': SCOPE_NOTE,
            'source_selection_verified': False, 'type_winrate_comparable': False,
            'rows': rows, 'historical_rows': history_rows,
            'as_of': state['as_of'], 'cohorts': state['cohorts'],
            'excluded_future_signals': state.get('excluded_future_signals', 0),
            'calendar_markets': state.get('calendar_markets', []),
            'benchmark_selection': state['config'].get('benchmark', {}),
            'pool_sha256': state['pool_sha256'], 'calendar_sha256': state['calendar_sha256'],
            'database_version': state['database_version'],
            'progress': {'done': len(records), 'total': len(state['jobs']),
                         'cohorts_done': state.get('cohorts_done', 0),
                         'cohorts_total': len(state.get('cohort_requests', []))},
            'limitations': [SCOPE_NOTE, '日线保守近似；不模拟竞价排队、容量与冲击。',
                            '样本来自当日缓存覆盖，不代表独立历史上市退市全集；市场参考不用于类型降权。',
                            '净收益为全现金单次决策；拒买保留现金收益0，未平仓/缺价不冒充已完成收益。',
                            '入场至实际退出的历史ST状态缺失或异常时列为未核验，不发布完成净收益。',
                            '同计划持有期、同退出重试规则；拒卖可能延长实际持有期，延迟数量单独披露。'],
            'samples': records[:int(state['config']['runtime']['api_sample_limit'])]}


def database_version(path):
    # Include WAL when present: DB mtime alone misses committed WAL changes.
    version = []
    for candidate in (Path(path), Path(str(path) + '-wal')):
        if candidate.exists():
            stat = candidate.stat()
            version.append([candidate.name, stat.st_size, stat.st_mtime_ns])
    return version


def artifact_status(base=BASE, pool_path=None):
    """Cheap dynamic API reader; never start work on an HTTP GET."""
    try:
        _, bt, output, fingerprint = settings(base)
        path = output / 'latest.json'
        if not path.is_file():
            return {'available': False, 'status': 'not_built', 'scope_note': SCOPE_NOTE}
        artifact = json.loads(path.read_text(encoding='utf-8'))
        reason = None
        if artifact.get('fingerprint') != fingerprint:
            reason = 'model_or_config_changed'
        elif pool_path and artifact.get('pool_sha256') != file_digest(pool_path):
            reason = 'pool_changed'
        elif artifact.get('database_version') != database_version(resolve_cache_dir(base) / 'bars.db'):
            reason = 'database_changed'
        elif artifact.get('calendar_sha256') != digest(json.loads(
                (resolve_cache_dir(base) / bt['coverage']['calendar_file']).read_text(encoding='utf-8'))):
            reason = 'calendar_changed'
        if reason:
            return {'available': False, 'status': 'stale', 'reason': reason,
                    'generated_at': artifact.get('generated_at'), 'scope_note': SCOPE_NOTE}
        return artifact
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {'available': False, 'status': 'unavailable', 'error': str(exc), 'scope_note': SCOPE_NOTE}


def _prepare(base, cache, cfg, bt, fingerprint, pool, calendar, as_of):
    sessions = sorted(day for day in calendar['sessions'] if day <= as_of)
    if not sessions or calendar.get('status') != 'success' or not calendar.get('independent_of_prices'):
        raise ValueError('independent successful trade calendar required')
    if as_of > calendar['end_date']:
        raise ValueError('calendar does not cover the data cutoff')
    jobs, cohorts, excluded_future = [], {}, 0
    entries = json.loads(pool.read_text(encoding='utf-8')).get('entries', [])
    seen = set()
    for item in entries:
        key = (str(item.get('code')), str(item.get('entry_date')), str(item.get('otype', '?')))
        if key in seen:
            continue
        seen.add(key)
        code, day, otype = key
        if not re.fullmatch(r'\d{6}\.(SH|SZ|BJ)', code) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day):
            raise ValueError('pool contains invalid code or signal date')
        if day > as_of:
            excluded_future += 1
            continue
        for horizon in cfg['horizons_sessions']:
            jobs.append({'kind': 'actual', 'code': code, 'signal_date': day,
                         'otype': otype, 'horizon_sessions': horizon})
    actual_dates = sorted({job['signal_date'] for job in jobs})
    earliest_actual = min(actual_dates, default=as_of)
    history_end = min(cfg['benchmark']['history_end'], as_of)
    history_sessions = pd.DatetimeIndex([day for day in sessions
        if cfg['benchmark']['history_start'] <= day <= history_end and day < earliest_actual])
    freq = cfg['benchmark']['history_frequency']
    history_dates = []
    if len(history_sessions):
        history_dates = pd.Series(history_sessions, index=history_sessions).resample(freq).max().dropna().dt.strftime('%Y-%m-%d').tolist()
    requests = []
    for kind, days, count in (
            ('paired_market', actual_dates, int(cfg['benchmark']['paired_samples_per_date'])),
            ('historical_market', history_dates, int(cfg['benchmark']['history_samples_per_date']))):
        for day in days:
            requests.append({'kind': kind, 'day': day, 'count': count})
    for job in jobs:
        job['id'] = digest(job)
    return {'status': 'partial', 'config': cfg, 'fingerprint': fingerprint,
            'pool_sha256': file_digest(pool), 'calendar_sha256': digest(calendar),
            'as_of': as_of, 'cost_model': bt['execution'], 'jobs': jobs,
            'excluded_future_signals': excluded_future,
            'cohorts': cohorts, 'calendar_markets': calendar.get('markets', []),
            'cohort_requests': requests, 'cohorts_done': 0,
            'results': {}, 'database_version': database_version(cache.db_path)}


def build(base=BASE, *, resume=True, as_of=None, db_path=None):
    """Run one configured budget, saving every checkpoint for an explicit rerun."""
    from data.pipeline_runtime import data_freshness
    base = Path(base)
    cfg, bt, output, fingerprint = settings(base)
    executable = load_config('backtest', strict=True)
    if any(executable[name] != bt[name] for name in ('execution', 'price_limits')):
        raise ValueError('review config must match the shared ledger executable configuration')
    cache = DailyCache(db_path or resolve_cache_dir(base) / 'bars.db', read_only=True)
    pool_files = list((base / 'logs').glob('pitch_track_pool_*.json'))
    if not pool_files:
        raise ValueError('no tracked signal pool found')
    pool = max(pool_files, key=lambda path: path.stat().st_mtime_ns)
    calendar_path = resolve_cache_dir(base) / bt['coverage']['calendar_file']
    calendar = json.loads(calendar_path.read_text(encoding='utf-8'))
    cutoff = as_of or data_freshness(cache.db_path).get('data_date')
    if not cutoff:
        raise ValueError('no sufficiently covered data cutoff')
    signature = digest([fingerprint, file_digest(pool), digest(calendar), cutoff, database_version(cache.db_path)])
    state_path = output / 'checkpoint.json'
    state = json.loads(state_path.read_text(encoding='utf-8')) if resume and state_path.is_file() else None
    if not state or state.get('signature') != signature:
        state = _prepare(base, cache, cfg, bt, fingerprint, pool, calendar, cutoff)
        state['signature'] = signature
    sessions = sorted(day for day in calendar['sessions'] if day <= cutoff)
    start_time, processed = time.monotonic(), 0
    deadline = start_time + float(cfg['runtime']['budget_seconds'])
    for request in state['cohort_requests'][state['cohorts_done']:]:
        if time.monotonic() >= deadline:
            break
        day, kind = request['day'], request['kind']
        warmup = (datetime.fromisoformat(day) - timedelta(days=int(bt['execution']['warmup_calendar_days']))).date().isoformat()
        try:
            codes, eligible = candidate_codes(cache, day, warmup, int(bt['execution']['min_listing_sessions']),
                cfg['adjust'], cfg['benchmark']['seed'], request['count'],
                calendar_markets=calendar.get('markets', []), deadline=deadline)
        except sqlite3.OperationalError as exc:
            if time.monotonic() >= deadline:
                break  # An interrupted metadata query is retried at the next explicit run.
            raise exc
        state['cohorts'].setdefault(day, {}).update({kind: len(codes), 'eligible_cached': eligible})
        for code in codes:
            for horizon in cfg['horizons_sessions']:
                job = {'kind': kind, 'code': code, 'signal_date': day, 'horizon_sessions': horizon}
                job['id'] = digest(job)
                state['jobs'].append(job)
        state['cohorts_done'] += 1
        state['updated_at'] = datetime.now().isoformat(timespec='seconds')
        atomic_json(state_path, state)
    warmed = {}
    for job in state['jobs']:
        if job['id'] in state['results']:
            continue
        if processed >= int(cfg['runtime']['max_jobs_per_run']) or time.monotonic() - start_time >= float(cfg['runtime']['budget_seconds']):
            break
        day = job['signal_date']
        if job['code'].split('.')[-1] not in calendar.get('markets', []):
            state['results'][job['id']] = {**job, 'net_return': None,
                'status': 'calendar_market_unverified', 'execution': {}}
            processed += 1
            continue
        # Fetch once per signal-day/code group; bounded warmup and end ensure no future data enters execution.
        key = (day, job['code'])
        if key not in warmed:
            warmup = (datetime.fromisoformat(day) - timedelta(days=int(bt['execution']['warmup_calendar_days']))).date().isoformat()
            day_pos = sessions.index(day) if day in sessions else len(sessions) - 1
            last_pos = min(len(sessions) - 1, day_pos + 1 + max(cfg['horizons_sessions']) + int(cfg['max_exit_retry_sessions']))
            warmed[key] = cache.get_daily_batch([job['code']], start=warmup, end=sessions[last_pos],
                                                adjust=cfg['adjust'], fields=FIELDS).get(job['code'])
        quote_sessions = [s for s in sessions if s >= (datetime.fromisoformat(day) - timedelta(days=int(bt['execution']['warmup_calendar_days']))).date().isoformat()]
        sample = replay(warmed[key], quote_sessions, day, job['code'], job['horizon_sessions'],
                        retry_sessions=int(cfg['max_exit_retry_sessions']),
                        min_history=int(bt['execution']['min_listing_sessions']))
        state['results'][job['id']] = {**job, **sample}
        processed += 1
        if processed % int(cfg['runtime']['checkpoint_every']) == 0:
            state['updated_at'] = datetime.now().isoformat(timespec='seconds')
            atomic_json(state_path, state)
    state['status'] = 'complete' if (len(state['results']) == len(state['jobs'])
        and state['cohorts_done'] == len(state['cohort_requests'])) else 'partial'
    _, _, _, final_fingerprint = settings(base)
    if (database_version(cache.db_path) != state['database_version']
            or final_fingerprint != fingerprint or file_digest(pool) != state['pool_sha256']
            or digest(json.loads(calendar_path.read_text(encoding='utf-8'))) != state['calendar_sha256']):
        state['status'] = 'input_changed'
    state['updated_at'] = datetime.now().isoformat(timespec='seconds')
    atomic_json(state_path, state)
    artifact = summarize(state)
    atomic_json(output / 'latest.json', artifact)
    return artifact


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--no-resume', action='store_true')
    parser.add_argument('--as-of', help='Explicit historical cutoff; never use later quotes')
    args = parser.parse_args()
    artifact = build(resume=not args.no_resume, as_of=args.as_of)
    print(json.dumps({key: artifact[key] for key in ('status', 'as_of', 'progress', 'rows', 'historical_rows')}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
