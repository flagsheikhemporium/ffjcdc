# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Monitoring never launches the expensive audit or authorizes a trade."""
import json
from datetime import datetime, timezone

import pytest

from data import automation_audit_probe as probe


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setattr(probe, 'BASE', tmp_path)
    monkeypatch.setattr(probe, 'load_config', lambda *a, **k: {'report_dir': 'reports'})
    monkeypatch.setattr(probe, 'resolve_cache_dir', lambda: tmp_path / 'missing-cache')
    monkeypatch.setattr(probe, 'data_freshness', lambda p: {'ok': True, 'reason': 'fresh'})
    (tmp_path / 'reports').mkdir()
    return {'maximum_report_age_s': 60, 'require_full_report': True,
            'report_pattern': '*.json', 'report_file': 'out.json'}


@pytest.mark.parametrize('blocked,expected', [(True, 'issues'), (False, 'success')])
def test_full_audit_summary_never_authorizes_buy(config, tmp_path, blocked, expected):
    (tmp_path / 'reports/a.json').write_text(json.dumps({'ts': '2026-11-03 10:00:00',
        'quick': False, 'blocked': blocked, 'fails': ['ST'] if blocked else []}))
    result = probe.inspect(config, now=datetime(2026, 11, 3, 10, 0, 30, tzinfo=timezone.utc))
    assert result['status'] == expected
    assert result['monitor_only'] and result['usable_for_buy'] is False
    assert not (tmp_path / 'missing-cache').exists()


def test_quick_report_cannot_replace_required_full_evidence(config, tmp_path):
    (tmp_path / 'reports/a.json').write_text(json.dumps({'ts': '2026-11-03 10:00:00', 'quick': True, 'blocked': False}))
    assert probe.inspect(config)['status'] == 'issues'


def test_old_complete_report_is_not_new_acceptance(config, tmp_path):
    (tmp_path / 'reports/a.json').write_text(json.dumps({'ts': '2026-11-02 10:00:00', 'quick': False, 'blocked': False}))
    result = probe.inspect(config, now=datetime(2026, 11, 3, 10, tzinfo=timezone.utc))
    assert result['status'] == 'issues' and '过期' in result['reasons'][0]


def test_freshness_failure_remains_visible(config, tmp_path, monkeypatch):
    (tmp_path / 'reports/a.json').write_text(json.dumps({'ts': '2026-11-03 10:00:00', 'quick': False, 'blocked': False}))
    monkeypatch.setattr(probe, 'data_freshness', lambda p: {'ok': False, 'reason': 'coverage below minimum'})
    result = probe.inspect(config, now=datetime(2026, 11, 3, 10, tzinfo=timezone.utc))
    assert result['status'] == 'issues' and 'coverage below minimum' in result['reasons']
