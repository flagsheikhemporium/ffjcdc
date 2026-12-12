"""One configurable, historically anchored monthly score contract."""
import pytest
from data import calendar_scoring


def test_historical_month_and_local_changes_apply_on_next_read(monkeypatch):
    config = {'version':'synthetic', 'months': {'2': {'bonus':3, 'label':'test'}}}
    monkeypatch.setattr(calendar_scoring, 'load_config', lambda *a, **k: config)
    result = calendar_scoring.month_effect('2020-02-12')
    assert result['as_of'] == '2020-02-12' and result['bonus'] == 3
    config['months']['2']['bonus'] = 9
    assert calendar_scoring.month_effect('2020-02-12')['bonus'] == 9
    assert calendar_scoring.month_effect('2020-03-12')['bonus'] == 0
    config['months']['2']['bonus'] = float('nan')
    with pytest.raises(ValueError):
        calendar_scoring.month_effect('2020-02-12')
