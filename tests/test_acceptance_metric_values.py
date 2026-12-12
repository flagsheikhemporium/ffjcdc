# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""非数值和非有限指标不能通过验收；不访问行情或生产归档。"""
import numpy as np
import pandas as pd
import pytest

from backtest.bt_report import evaluate_acceptance


def acceptance(metrics):
    returns = pd.Series(np.tile([.002, -.0001], 500),
                        index=pd.bdate_range('2020-01-01', periods=1000))
    execution = {'version': 'synthetic-verified', 'active_sessions': len(returns),
                 'violations': [], 'warnings': []}
    coverage = {'reference': {'calendar': {'status': 'verified'},
                              'historical_universe': {'status': 'verified'}},
                'by_year': [{'historical_st_coverage': 1., 'turn_coverage': 1.}],
                'requires_turnover': True}
    return evaluate_acceptance(returns, metrics=metrics, execution=execution, coverage=coverage)


@pytest.mark.parametrize('key', ['annual_return', 'sharpe'])
@pytest.mark.parametrize('value', [float('nan'), float('inf'), float('-inf'),
                                  True, False, np.bool_(True), None, '1.5'])
def test_unknown_metric_remains_observation_without_false_failure_or_pass(key, value):
    metrics = {'annual_return': .2, 'sharpe': 1.5, key: value}
    result = acceptance(metrics)
    assert result['verdict'] == '观察'
    assert not result['violations']
    assert any('未知或非有限' in reason for reason in result['reasons'])


@pytest.mark.parametrize('key', ['annual_return', 'sharpe'])
def test_missing_metric_cannot_pass(key):
    metrics = {'annual_return': .2, 'sharpe': 1.5}
    del metrics[key]
    assert acceptance(metrics)['verdict'] == '观察'


@pytest.mark.parametrize('annual', [0., -.1])
def test_known_nonpositive_annual_return_keeps_invalid_verdict(annual):
    result = acceptance({'annual_return': annual, 'sharpe': 1.5})
    assert result['verdict'] == '无效'
    assert '年化收益非正' in result['violations']


def test_finite_numpy_metrics_can_pass_with_verified_fixture_evidence():
    result = acceptance({'annual_return': np.float64(.2), 'sharpe': np.float64(1.5)})
    assert result['verdict'] == '有效'
    assert result['violations'] == result['reasons'] == []


def test_oversized_numeric_metric_does_not_raise_or_pass():
    result = acceptance({'annual_return': 10 ** 1000, 'sharpe': 1.5})
    assert result['verdict'] == '观察'


def test_malformed_metrics_mapping_cannot_pass():
    result = acceptance(True)
    assert result['verdict'] == '观察'
