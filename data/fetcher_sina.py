"""新浪原始日线适配：只保留真实报价日期，元数据按生效日连接，绝不填充价格。"""
import json
import re
import shutil
import subprocess

import numpy as np
import pandas as pd

from data.config import load_config


def _text(url, timeout):
    executable = shutil.which('curl')
    if not executable:
        raise RuntimeError('新浪HTTP适配需要curl客户端')
    result = subprocess.run([executable, '--noproxy', '*', '--fail', '--silent', '--show-error',
                             '--max-time', str(timeout), url], capture_output=True,
                            timeout=float(timeout) + 2, check=False)
    if result.returncode:
        raise ConnectionError(f'新浪日线网络失败(curl {result.returncode})')
    return result.stdout.decode('utf-8')


def _decode_history(text):
    from akshare.stock.cons import hk_js_decode
    from py_mini_racer import MiniRacer
    # 只运行随依赖安装的解码器，远端载荷仅作为字符串参数传入。
    payload = json.loads(text.split('=', 1)[1].split(';', 1)[0].strip())
    with MiniRacer() as decoder:
        decoder.eval(hk_js_decode)
        return decoder.call('d', payload)


def _object(text):
    from akshare.utils import demjson
    return demjson.decode(text[text.index('{'):text.rindex('}') + 1])


def _asof(frame, records, name):
    if records and isinstance(records[0], dict):
        date_key, value_key = ('d', 'f') if name == 'factor' else ('date', 'amount')
        records = [(record[date_key], record[value_key]) for record in records]
    metadata = pd.DataFrame(records, columns=['date', name])
    metadata['date'] = pd.to_datetime(metadata['date'], errors='raise', utc=True).dt.tz_convert(None).dt.normalize()
    metadata[name] = pd.to_numeric(metadata[name], errors='raise')
    if name == 'outstanding_share':
        # 同日相互矛盾的股本在下一次明确事件前保持未知；不影响后续有独立值的区间。
        metadata = metadata.groupby('date', as_index=False)[name].agg(
            lambda values: values.iloc[0] if values.nunique(dropna=False) == 1 and
            np.isfinite(values.iloc[0]) and values.iloc[0] > 0 else np.nan)
    elif metadata.date.duplicated().any() or not np.isfinite(metadata[name]).all() or (metadata[name] <= 0).any():
        raise ValueError(f'新浪{name}元数据重复或无效')
    return pd.merge_asof(frame.sort_values('date'), metadata.sort_values('date'), on='date', direction='backward')


def fetch_daily(symbol, start, end, adjust='qfq'):
    if not re.fullmatch(r'(sh|sz)\d{6}', symbol) or adjust not in ('none', 'qfq', 'hfq'):
        raise ValueError('新浪需要沪深六位代码和已知复权口径')
    cfg = load_config('daily_sources', strict=True)['sources']['akshare']
    timeout = float(cfg['request_timeout_s'])
    rows = _decode_history(_text(cfg['history_endpoint'].format(symbol=symbol), timeout))
    frame = pd.DataFrame(rows)
    if frame.empty:
        return frame
    frame['date'] = pd.to_datetime(frame.date, errors='raise', utc=True).dt.tz_convert(None).dt.normalize()
    if frame.date.duplicated().any():
        raise ValueError('新浪原始日线日期重复')
    for column in ('open', 'high', 'low', 'close', 'volume', 'amount'):
        frame[column] = pd.to_numeric(frame[column], errors='coerce')
    frame = frame.sort_values('date')
    if adjust != 'none':
        factors = _object(_text(cfg['factor_endpoint'].format(symbol=symbol, adjust=adjust), timeout))
        values = factors.get('data')
        if values == [] and int(factors.get('total', -1)) == 0:
            frame['factor'] = 1.0  # 供应商明确表示无复权事件
        elif values and int(factors.get('total', len(values))) == len(values):
            frame = _asof(frame, values, 'factor')
            if frame.factor.isna().any():
                raise ValueError('新浪复权因子未覆盖原始报价')
        else:
            raise ValueError('新浪复权因子不完整')
        for column in ('open', 'high', 'low', 'close'):
            frame[column] = frame[column] / frame.factor if adjust == 'qfq' else frame[column] * frame.factor
    frame['turnover'] = np.nan
    try:
        text = _text(cfg['shares_endpoint'].format(symbol=symbol), timeout)
        from akshare.utils import demjson
        records = demjson.decode(text[text.index('['):text.rindex(']') + 1])
        frame = _asof(frame, records, 'outstanding_share')
        frame['turnover'] = frame.volume / (frame.outstanding_share * 10000)
    except (ValueError, KeyError, TypeError, ConnectionError, subprocess.TimeoutExpired):
        pass  # 缺少流通股元数据时换手率保持未知，不伪造零换手
    left, right = pd.Timestamp(start), pd.Timestamp(end)
    frame = frame.loc[frame.date.between(left, right)].copy()
    frame['date'] = frame.date.dt.strftime('%Y-%m-%d')
    return frame.reset_index(drop=True)
