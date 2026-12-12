# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""合成样本外路径：每个日期只由当时最新一轮模型计入一次。"""
import numpy as np
import pandas as pd
import pytest

from validation.walk_forward import walk_forward_validation


def data(n=10):
    return pd.DataFrame({'x': np.arange(n)}, index=pd.bdate_range('2024-01-01', periods=n))


def test_overlapping_windows_use_latest_refit_once_and_compound_one_dated_path():
    frame = data()
    evaluated = []

    def train(sample):
        return (sample['x'].iloc[-1] + 1) / 1000

    def evaluate(model, sample):
        evaluated.append(sample.index)
        return pd.Series(model, index=sample.index).iloc[::-1]  # 按日期对齐，而非误用数组顺序。

    result = walk_forward_validation(frame, train, evaluate, train_window=4, test_window=4, step=2)
    expected = pd.Series([.004, .004, .006, .006, .006, .006], index=frame.index[4:], name='return')
    pd.testing.assert_series_equal(result.oos_returns, expected)
    pd.testing.assert_series_equal(result.oos_nav, (1 + expected).cumprod().rename('nav'))
    assert result.n_rounds == 2
    assert result.n_oos_dates == 6
    assert result.oos_returns.index.is_unique
    assert result.oos_returns.index.equals(frame.index[4:])
    assert result.oos_policy == 'refit_at_step_full_windows'
    assert result.train_reference == 'pooled_in_sample_windows'
    assert result.unscored_tail_sessions == 0
    assert result.test_annualized == pytest.approx((1 + expected).prod() ** (252 / 6) - 1)
    assert result.rounds[0]['test_return'] == pytest.approx(1.004 ** 2 - 1)
    assert result.rounds[0]['test_end'] == str(frame.index[5])
    assert result.rounds[0]['planned_test_end'] == str(frame.index[7])
    assert evaluated[0].equals(frame.index[4:6])  # 首轮评价不获得下一次重训后的数据。


def test_exactly_one_complete_window_is_not_discarded():
    frame = data(8)
    result = walk_forward_validation(frame, lambda _: None, lambda _, x: np.full(len(x), .01),
                                     train_window=4, test_window=4, step=2)
    assert result.n_rounds == 1
    assert result.n_oos_dates == 4
    assert result.oos_nav.iloc[-1] == pytest.approx(1.01 ** 4)


def test_incomplete_tail_is_reported_without_repeated_or_fabricated_returns():
    frame = data(11)
    result = walk_forward_validation(frame, lambda _: None, lambda _, x: np.zeros(len(x)),
                                     train_window=4, test_window=4, step=2)
    assert result.unscored_tail_sessions == 1
    assert result.oos_returns.index.equals(frame.index[4:10])
    short = walk_forward_validation(frame.iloc[:6], lambda _: None, lambda _, x: np.zeros(len(x)),
                                    train_window=4, test_window=4, step=2)
    assert short.n_rounds == short.n_oos_dates == 0
    assert short.oos_returns.empty and short.oos_nav.empty
    assert short.unscored_tail_sessions == 2


@pytest.mark.parametrize('kwargs', [{'step': 5}, {'step': 0}, {'train_window': True}, {'test_window': -1}])
def test_invalid_or_gapped_windows_are_rejected(kwargs):
    parameters = {'train_window': 4, 'test_window': 4, 'step': 2, **kwargs}
    with pytest.raises(ValueError):
        walk_forward_validation(data(), lambda _: None, lambda _, x: np.zeros(len(x)), **parameters)


@pytest.mark.parametrize('bad_values', [lambda x: np.full(len(x), np.nan),
                                        lambda x: np.zeros(len(x) - 1),
                                        lambda x: pd.Series(0., index=x.index + pd.Timedelta(days=100)),
                                        lambda x: np.full(len(x), -1.01)])
def test_missing_misaligned_or_impossible_returns_cannot_become_flat_nav(bad_values):
    with pytest.raises(ValueError):
        walk_forward_validation(data(), lambda _: None, lambda _, x: bad_values(x),
                                train_window=4, test_window=4, step=2)


def test_duplicate_dates_are_rejected_before_training():
    frame = data()
    frame.index = frame.index.where(np.arange(len(frame)) != 5, frame.index[4])
    with pytest.raises(ValueError, match='日期'):
        walk_forward_validation(frame, lambda _: pytest.fail('不应训练重复日期'), lambda *_: None,
                                train_window=4, test_window=4, step=2)
