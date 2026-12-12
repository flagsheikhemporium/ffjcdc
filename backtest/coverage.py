# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Independent reference evidence for backtest coverage; never infer a census from prices."""
import json
import math
from datetime import date
from pathlib import Path

from data.config import load_config, resolve_cache_dir


def _day(value):
    return date.fromisoformat(str(value)[:10]).isoformat()


def reference_coverage(panel, start, end, cache_dir=None):
    """Compare observed dates/securities with explicitly sourced reference files.

    A current stock directory is not a historical census. The census input must
    declare its historical scope, independent sources and dated listing events.
    Missing or partial evidence stays unverified rather than becoming a pass.
    """
    cfg = load_config('backtest', strict=True)['coverage']
    root = Path(cache_dir or resolve_cache_dir())
    start, end = _day(start), _day(end)
    observed = panel['close'].loc[start:end]
    result = {}
    try:
        path = Path(cfg['calendar_file'])
        path = path if path.is_absolute() else root / path
        data = json.loads(path.read_text(encoding='utf-8'))
        sessions = []
        for item in data['sessions']:
            if isinstance(item, dict):
                if item.get('is_open') not in (1, True, '1'):
                    continue
                item = item['date']
            sessions.append(_day(item))
        if (data.get('status') != 'success' or data.get('independent_of_prices') is not True
                or not data.get('raw_sha256') or not sessions
                or _day(data.get('start_date')) > start or _day(data.get('end_date')) < end
                or not set(cfg['required_markets']).issubset(data.get('markets', []))):
            raise ValueError('独立交易日历来源或市场/日期范围未核验完整')
        expected = sorted({day for day in sessions if start <= day <= end})
        if not expected:
            raise ValueError('独立交易日历在回测区间没有交易日')
        actual = set(observed.index.astype(str).str[:10])
        missing = sorted(set(expected) - actual)
        unexpected = sorted(actual - set(expected))
        result['calendar'] = {'status': 'incomplete' if missing or unexpected else 'verified',
                              'source': str(path), 'raw_sha256': data['raw_sha256'],
                              'expected_sessions': len(expected), 'missing_sessions': missing,
                              'unexpected_sessions': unexpected}
    except (OSError, ValueError, TypeError, KeyError) as exc:
        expected = []
        result['calendar'] = {'status': 'unverified', 'reason': str(exc)}
    try:
        path = Path(cfg['historical_census_file'])
        path = path if path.is_absolute() else root / path
        data = json.loads(path.read_text(encoding='utf-8'))
        sources = data.get('sources')
        if (data.get('status') != 'verified' or data.get('independent_of_prices') is not True
                or _day(data.get('coverage_start')) > start or _day(data.get('coverage_end')) < end
                or not set(cfg['required_markets']).issubset(data.get('markets', []))
                or not isinstance(sources, list) or not sources
                or any(not isinstance(s, dict) or not s.get('source') or not s.get('raw_sha256')
                       for s in sources)):
            raise ValueError('历史上市/退市全集缺少独立来源、完整市场或日期范围证据')
        securities = data['securities']
        if not isinstance(securities, list) or not securities:
            raise ValueError('历史证券全集为空')
        events = {}
        for item in securities:
            code = str(item['code'])
            if code in events or code.split('.')[-1] not in cfg['required_markets']:
                raise ValueError('历史证券全集存在重复代码或未声明市场')
            listed = _day(item['listed_date'])
            delisted = _day(item['delisted_date']) if item.get('delisted_date') else None
            if delisted and delisted < listed:
                raise ValueError('退市日期早于上市日期')
            events[code] = (listed, delisted)
        if not expected:
            raise ValueError('独立交易日历未核验，不能认证逐日证券覆盖')
        missing_rows = expected_rows = unexpected_rows = 0
        by_year = {}
        for day in expected:
            required = {code for code, (listed, delisted) in events.items()
                        if listed <= day and (delisted is None or day < delisted)}
            available = (set(observed.loc[day].dropna().index) if day in observed.index else set())
            missing = len(required - available)
            unexpected = len(available - required)
            missing_rows += missing
            unexpected_rows += unexpected
            expected_rows += len(required)
            yearly = by_year.setdefault(day[:4], {'expected_security_sessions': 0, 'missing_security_sessions': 0,
                                                  'unexpected_security_sessions': 0})
            yearly['expected_security_sessions'] += len(required)
            yearly['missing_security_sessions'] += missing
            yearly['unexpected_security_sessions'] += unexpected
        if not expected_rows:
            raise ValueError('历史证券全集在区间内没有可核验证券')
        result['historical_universe'] = {
            'status': 'incomplete' if missing_rows or unexpected_rows else 'verified', 'source': str(path),
            'sources': sources, 'expected_security_sessions': expected_rows,
            'missing_security_sessions': missing_rows, 'unexpected_security_sessions': unexpected_rows,
            'by_year': by_year}
    except (OSError, ValueError, TypeError, KeyError) as exc:
        result['historical_universe'] = {'status': 'unverified', 'reason': str(exc)}
    return result


def acceptance_limits(coverage):
    """Coverage limits only downgrade conclusions; execution violations stay separate."""
    cfg = load_config('backtest', strict=True)['coverage']
    if not isinstance(coverage, dict):
        return ['缺少独立历史覆盖验收证据']
    reasons = []
    for key, label in [('calendar', '独立交易日历'), ('historical_universe', '历史上市/退市全集')]:
        reference = coverage.get('reference')
        item = reference.get(key, {}) if isinstance(reference, dict) else {}
        if not isinstance(item, dict) or item.get('status') != 'verified':
            reasons.append(label + '覆盖未通过独立验收')
    yearly = coverage.get('by_year')
    if not isinstance(yearly, list) or not yearly:
        reasons.append('缺少分年字段覆盖证据')
    else:
        for row in yearly:
            def valid_fraction(key, minimum):
                value = row.get(key) if isinstance(row, dict) else None
                return (isinstance(value, (int, float)) and not isinstance(value, bool)
                        and math.isfinite(value) and 0 <= value <= 1 and value >= minimum)
            if not valid_fraction('historical_st_coverage', float(cfg['minimum_st_coverage'])):
                reasons.append('历史ST字段覆盖不足')
            if coverage.get('requires_turnover') and not valid_fraction('turn_coverage', float(cfg['minimum_turn_coverage'])):
                reasons.append('换手率字段覆盖不足')
    financials = coverage.get('financials')
    if isinstance(financials, dict):
        if financials.get('periods_verified') is not True:
            reasons.append('PIT财报整季完整性未核验')
        reasons.extend(financials.get('limitations') or [])
    return reasons
