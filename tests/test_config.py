# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""config/params.yaml 兜底测试（load_params）。"""
import shutil
from pathlib import Path

import data.config as config
from data.config import load_params
import pytest


def test_load_params_has_key_sections():
    cfg = load_params()
    for sec in ("data", "factors", "risk", "backtest", "regime"):
        assert sec in cfg, f"配置段缺失: {sec}"


def test_load_params_cleans_placeholder(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    shutil.copy(config.CONFIG_DIR / "params.yaml.example", cfg_dir / "params.yaml.example")
    monkeypatch.setattr(config, "CONFIG_DIR", cfg_dir)
    cfg = config.load_params()
    assert cfg["data"].get("tushare_token") is None


def test_catalog_defaults_override_and_reload(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    (tmp_path / "catalog.yaml.example").write_text("nested: {a: 1, b: 2}\nitems: [first, second]\n")
    local = tmp_path / "catalog.yaml"
    local.write_text("nested: {b: 3}\nitems: []\n")
    assert config.load_config("catalog") == {"nested": {"a": 1, "b": 3}, "items": []}
    local.write_text("nested: {b: 4}\n")
    assert config.load_config("catalog")["nested"]["b"] == 4


def test_broken_local_config_falls_back_or_fails_explicitly(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    (tmp_path / "catalog.yaml.example").write_text("pool: [one]\n")
    (tmp_path / "catalog.yaml").write_text("pool: [\n")
    assert config.load_config("catalog") == {"pool": ["one"]}
    with pytest.raises(config.ConfigError):
        config.load_config("catalog", strict=True)
    assert config.load_config("absent") == {}
    with pytest.raises(config.ConfigError):
        config.load_config("absent", strict=True)


def test_cache_path_respects_local_params_and_environment(tmp_path):
    directory = tmp_path / "config"
    directory.mkdir()
    path = directory / "params.yaml"
    path.write_text("data: {cache_dir: custom-cache}\n")
    assert config.resolve_cache_dir(tmp_path, environ={}) == tmp_path / "custom-cache"
    assert config.resolve_cache_dir(tmp_path, environ={"LWQUANT_CACHE_DIR": "env-cache"}) == tmp_path / "env-cache"
    path.write_text('data: {cache_dir: "<your-config>"}\n')
    assert config.resolve_cache_dir(tmp_path, environ={}) == tmp_path / "data/cache"


def test_shared_catalogs_and_templates_are_releaseable():
    from data.catalogs import ui_catalog, persona_names
    from scripts._release_filter import should_skip
    from scripts.update import allowed
    from scripts.build_update import allowed as build_allowed
    assert ui_catalog()["navigation"]["primary"]
    assert persona_names()
    for path in config.CONFIG_DIR.glob("*.yaml.example"):
        template = f"config/{path.name}"
        assert not should_skip(template)
        assert allowed(template)
        assert build_allowed(template)
        assert should_skip(template.removesuffix(".example"))


def test_all_shipped_templates_parse_without_local_overrides(tmp_path, monkeypatch):
    templates = list(config.CONFIG_DIR.glob("*.yaml.example"))
    for template in templates:
        shutil.copy(template, tmp_path / template.name)
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    for template in templates:
        name = template.name.removesuffix(".yaml.example")
        assert isinstance(config.load_config(name, strict=True), dict)
