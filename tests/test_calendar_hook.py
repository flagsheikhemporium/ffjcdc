"""日历窗口来自动态配置；跨年、边界与缺失登记不制造隐式加分。"""
import functools

import pytest

from data import calendar_hook
from data.config import load_config


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setattr(calendar_hook, "load_config", functools.partial(load_config, config_dir=tmp_path))
    return tmp_path / "calendar_windows.yaml"


def _write(path, windows):
    import yaml
    path.write_text(yaml.safe_dump({"windows": windows}), encoding="utf-8")


def _window(**overrides):
    return {"id": "synthetic", "label": "合成窗口", "start": "2030-12-30",
            "end": "2031-01-03", "bonus": 2, "evidence": "synthetic only", **overrides}


def test_cross_year_window_and_closed_date_boundaries(registry):
    _write(registry, [_window()])
    assert calendar_hook.get_window("2030-12-29") is None
    assert calendar_hook.get_window("2030-12-30")["days_left"] == 4
    assert calendar_hook.get_window("2031-01-01")["bonus"] == 2
    assert calendar_hook.get_window("2031-01-03")["days_left"] == 0
    assert calendar_hook.get_window("2031-01-04") is None
    assert calendar_hook.get_window("2032-01-01") is None


def test_upcoming_crosses_year_sorts_and_includes_horizon_boundary(registry):
    _write(registry, [_window(id="later", start="2031-01-02"), _window(id="first")])
    out = calendar_hook.upcoming("2030-12-29", horizon_days=4)
    assert [w["window"] for w in out] == ["first", "later"]
    assert [w["days_to"] for w in out] == [1, 4]
    assert calendar_hook.upcoming("2030-12-30", horizon_days=0) == []
    assert [w["window"] for w in calendar_hook.upcoming("2030-12-30", horizon_days=3)] == ["later"]


def test_configuration_is_reloaded_without_restart(registry):
    _write(registry, [_window()])
    assert calendar_hook.get_window("2031-01-01")["bonus"] == 2
    _write(registry, [_window(bonus=-5)])
    assert calendar_hook.get_window("2031-01-01")["bonus"] == -5
    _write(registry, [])
    assert calendar_hook.get_window("2031-01-01") is None
    assert calendar_hook.upcoming("2030-12-29") == []


def test_missing_or_malformed_configuration_has_no_active_window(registry):
    assert calendar_hook.get_window("2031-01-01") is None
    assert calendar_hook.upcoming("2030-12-29") == []
    registry.write_text("windows: [", encoding="utf-8")
    assert calendar_hook.get_window("2031-01-01") is None
    assert calendar_hook.upcoming("2030-12-29") == []
    registry.write_text("windows: null", encoding="utf-8")
    assert calendar_hook.get_window("2031-01-01") is None


def test_template_fallback_and_explicit_empty_override(registry):
    template = registry.with_name("calendar_windows.yaml.example")
    _write(template, [_window()])
    assert calendar_hook.get_window("2031-01-01")["window"] == "synthetic"
    _write(registry, [])
    assert calendar_hook.get_window("2031-01-01") is None
    registry.write_text("windows: [", encoding="utf-8")
    assert calendar_hook.get_window("2031-01-01") is None


def test_invalid_entries_and_disabled_windows_are_skipped(registry):
    _write(registry, [_window(start="bad"), _window(end="2030-01-01"), _window(bonus=float("nan")),
                      _window(bonus=True), _window(enabled=False), _window(evidence={}),
                      _window(id="valid")])
    assert calendar_hook.get_window("2031-01-01")["window"] == "valid"
    assert [w["window"] for w in calendar_hook.upcoming("2030-12-29")] == ["valid"]


@pytest.mark.parametrize("value", ["invalid", "2030-02-30", "", 123])
def test_invalid_requested_date_is_safe(registry, value):
    _write(registry, [_window()])
    assert calendar_hook.get_window(value) is None
    assert calendar_hook.upcoming(value) == []


@pytest.mark.parametrize("horizon", [-1, 1.5, None, True])
def test_invalid_horizon_is_safe(registry, horizon):
    _write(registry, [_window()])
    assert calendar_hook.upcoming("2030-12-29", horizon_days=horizon) == []
