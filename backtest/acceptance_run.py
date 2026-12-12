#!/usr/bin/env python3
# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Bounded real-cache acceptance; default instant strategies only, never fetch quotes.

Run: .venv/bin/python -B backtest/acceptance_run.py --start 2021-01-01 --end 2025-12-31
Each strategy runs in a fresh process with a time limit. Input/model/config hashes
are saved with its derived return archive. Failures remain explicit in status.json.
"""
import argparse
import concurrent.futures
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False, default=str))
    temporary.replace(path)


def summarize(directory):
    """Render verified worker outputs; yearly slices retain continuous holdings."""
    import pandas as pd
    from backtest.bt_report import compute_metrics
    directory = Path(directory)
    status = json.loads((directory / 'status.json').read_text())
    lines = ['# 本地策略收益验收', '',
             f'窗口：{status["start"]} 至 {status["end"]}；状态：{status["status"]}。', '',
             '命令：', '```sh',
             '.venv/bin/python -B backtest/acceptance_run.py '
             f'--start {status["start"]} --end {status["end"]} --timeout {status["timeout_per_strategy_s"]} '
             f'--jobs {status.get("jobs", 1)} --strategies ' + ' '.join(status['strategies']),
             '```', '', '|策略|运行状态|年化|最大回撤|夏普|月胜率|验收|',
             '|---|---|---:|---:|---:|---:|---|']
    completed = []
    for run in status['runs']:
        if run['status'] != 'completed':
            lines.append(f'|{run["strategy"]}|{run["status"]}|—|—|—|—|未生成收益|')
            continue
        completed.append(run)
        metrics = run['metrics']
        lines.append(f'|{run["strategy"]}|完成|{metrics["annual_return"]:.2%}|{metrics["max_drawdown"]:.2%}'
                     f'|{metrics["sharpe"]:.3f}|{metrics.get("monthly_win_rate", 0):.2%}|{run["verdict"]}|')
        archive = json.loads(Path(run['archive']['json_path']).read_text())
        records = archive['returns']
        returns = pd.Series([row['ret'] for row in records], index=pd.to_datetime([row['date'] for row in records]))
        run['yearly_metrics'] = {str(year): compute_metrics(group)
                                 for year, group in returns.groupby(returns.index.year)}
        write(directory / f'{run["strategy"]}.json', run)
    lines += ['', '分年指标是整段连续持仓收益的年度切片，未在年初重启账户。', '',
              '|策略|年份|收益|最大回撤|夏普|交易日|', '|---|---|---:|---:|---:|---:|']
    for run in completed:
        for year, metrics in run['yearly_metrics'].items():
            lines.append(f'|{run["strategy"]}|{year}|{metrics["total_return"]:.2%}'
                         f'|{metrics["max_drawdown"]:.2%}|{metrics["sharpe"]:.3f}|{metrics["n_days"]}|')
    if completed:
        lines += ['', '缓存覆盖（观察值，未与历史交易所上市/退市全集逐日对账）：', '',
                  '|年|交易日|证券并集|可交易行数|每日最少可交易证券|turn非空率|ST非空率|',
                  '|---|---:|---:|---:|---:|---:|---:|']
        for year in completed[0]['coverage']['by_year']:
            lines.append(f'|{year["year"]}|{year["observed_sessions"]}|{year["observed_securities"]}'
                         f'|{year["tradable_rows"]}|{year["min_daily_tradable"]}'
                         f'|{year["turn_coverage"]:.2%}|{year["historical_st_coverage"]:.2%}|')
        lines += ['', '非空率不证明历史ST真实；日线执行未验证集合竞价、冲击、容量、退市回收。'
                  '2019年前换手结论禁止；本次未使用2019年前换手。']
    for run in status['runs']:
        lines += ['', f'## {run["strategy"]}', '']
        if run['status'] != 'completed':
            lines.append('阻断原因：' + str(run.get('error', run['status'])))
            continue
        lines += ['验收理由：' + '；'.join(run['acceptance'].get('reasons', [])), '',
                  f'归档：[{Path(run["archive"]["json_path"]).name}]({run["archive"]["json_path"]})', '',
                  f'数据 SHA256：`{run["provenance"]["data_sha256"]}`', '',
                  f'模型 SHA256：`{run["provenance"]["model_sha256"]}`', '',
                  f'配置 SHA256：`{run["provenance"]["configuration_sha256"]}`']
        financials = run['coverage'].get('financials')
        if financials:
            signals = financials['by_signal']
            lines += ['', '财务输入：' + financials['source'], '',
                      '版本政策：' + financials['revision_policy'], '',
                      f'已完整下载报告期 {len(financials.get("complete_periods") or [])} 个；'
                      f'财报记录 {financials.get("rows", "未记录")} 条；'
                      f'各月可评分证券 {min(r["scored_securities"] for r in signals)}'
                      f' 至 {max(r["scored_securities"] for r in signals)} 只。', '',
                      '当前修订值仅从该版本披露日开始可用；被覆盖的原始版本未恢复，历史截面存在缺口，不能升级为有效。']
    lines += ['', '归档保留各次历史记录；新文件携带面板、模型源码与有效配置指纹。'
              '本报告仅含派生收益、覆盖统计和哈希，不导出第三方原始行情。', '']
    (directory / 'report.md').write_text('\n'.join(lines), encoding='utf-8')
    write(directory / 'status.json', status)
    return directory / 'report.md'


def worker(strategy, start, end, destination):
    from backtest.bt_runner import list_strategies, run_backtest
    meta = list_strategies()[strategy]
    defaults = meta.get('defaults', {})
    began = time.monotonic()
    try:
        result = run_backtest(strategy, int(defaults['topn']), int(defaults['stocks']), start, end)
        payload = {key: result[key] for key in ('metrics', 'verdict', 'acceptance', 'execution',
                                               'provenance', 'coverage', 'params', 'archive')}
        payload.update(strategy=strategy, status='completed', elapsed_s=round(time.monotonic() - began, 3))
        write(destination, payload)
        print(json.dumps({'strategy': strategy, 'status': 'completed', 'metrics': result['metrics'],
                          'verdict': result['verdict'], 'elapsed_s': payload['elapsed_s']}, ensure_ascii=False), flush=True)
        return 0
    except Exception as exc:
        import traceback
        traceback.print_exc()
        payload = {'strategy': strategy, 'status': 'blocked' if isinstance(exc, (ValueError, FileNotFoundError)) else 'failed',
                   'error_type': type(exc).__name__, 'error': str(exc),
                   'elapsed_s': round(time.monotonic() - began, 3), 'start': start, 'end': end}
        write(destination, payload)
        print(json.dumps(payload, ensure_ascii=False), flush=True)
        return 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--start', default='2021-01-01')
    parser.add_argument('--end', default='2025-12-31')
    parser.add_argument('--strategies', nargs='+')
    parser.add_argument('--timeout', type=int, default=600, help='seconds per strategy; hard upper bound')
    parser.add_argument('--jobs', type=int, default=1, help='1..4 isolated concurrent strategy workers')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--worker', help=argparse.SUPPRESS)
    parser.add_argument('--summarize', type=Path, help='rebuild report from existing derived archives only')
    args = parser.parse_args()
    if args.summarize:
        print(summarize(args.summarize))
        return 0
    if args.worker:
        return worker(args.worker, args.start, args.end, args.output)
    from backtest.bt_runner import list_strategies
    registry = list_strategies()
    selected = args.strategies or [key for key, value in registry.items() if value.get('instant') is True]
    if not selected or len(selected) > 8 or not 1 <= args.timeout <= 1800 or not 1 <= args.jobs <= 4:
        parser.error('choose 1..8 strategies, 1..4 jobs and a 1..1800 second timeout')
    if any(key not in registry or registry[key].get('instant') is not True for key in selected):
        parser.error('only configured instant strategies are accepted; unbounded factor_all is excluded')
    now = datetime.now(ZoneInfo('Asia/Shanghai'))
    directory = args.output or BASE / 'output' / 'backtest_acceptance' / now.strftime('%Y%m%d_%H%M%S_%f')
    directory = directory.resolve()
    status = {'started_at': now.isoformat(), 'start': args.start, 'end': args.end,
              'timeout_per_strategy_s': args.timeout, 'jobs': args.jobs,
              'strategies': selected, 'runs': [], 'status': 'running'}
    write(directory / 'status.json', status)
    environment = dict(os.environ, OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', MKL_NUM_THREADS='1')
    def run_one(strategy):
        target = directory / f'{strategy}.json'
        print(f'RUN {strategy}: {args.start}..{args.end}; timeout={args.timeout}s', flush=True)
        command = [sys.executable, '-B', str(Path(__file__).resolve()), '--worker', strategy,
                   '--start', args.start, '--end', args.end, '--output', str(target)]
        with (directory / f'{strategy}.log').open('w') as log:
            try:
                process = subprocess.run(command, cwd=BASE, env=environment, stdout=log, stderr=subprocess.STDOUT,
                                         timeout=args.timeout, check=False)
                if target.exists():
                    run = json.loads(target.read_text())
                else:
                    run = {'strategy': strategy, 'status': 'failed', 'error': f'worker exited {process.returncode} without result'}
            except subprocess.TimeoutExpired:
                run = {'strategy': strategy, 'status': 'timeout', 'error': f'exceeded {args.timeout}s'}
        return run
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as executor:
        futures = [executor.submit(run_one, strategy) for strategy in selected]
        for future in concurrent.futures.as_completed(futures):
            run = future.result()
            status['runs'].append(run)
            write(directory / 'status.json', status)
            print(json.dumps({key: run.get(key) for key in ('strategy', 'status', 'verdict', 'metrics', 'error', 'elapsed_s')}, ensure_ascii=False), flush=True)
    status['runs'].sort(key=lambda run: selected.index(run['strategy']))
    status['status'] = 'completed' if all(run['status'] == 'completed' for run in status['runs']) else 'completed_with_issues'
    status['finished_at'] = datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()
    write(directory / 'status.json', status)
    summarize(directory)
    print('REPORT ' + str(directory / 'status.json'), flush=True)
    return 0 if status['status'] == 'completed' else 2


if __name__ == '__main__':
    raise SystemExit(main())
