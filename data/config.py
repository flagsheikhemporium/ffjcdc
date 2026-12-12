# free signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""Shared YAML configuration: shipped templates, local overrides, and safe paths.

Configuration is read on demand so edits take effect without restarting a process.
Templates hold the defaults; code does not maintain a second business registry.
"""
import logging
import os
import re
from pathlib import Path

import yaml

BASE = Path(__file__).resolve().parent.parent
CONFIG_DIR = BASE / "config"
_PLACEHOLDER = "<your-config>"
_LOG = logging.getLogger(__name__)


class ConfigError(ValueError):
    """A requested configuration is missing or malformed."""


def _clean(value):
    if isinstance(value, str) and _PLACEHOLDER in value:
        return None
    if isinstance(value, dict):
        return {key: _clean(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_clean(item) for item in value]
    return value


def _merge(defaults, overrides):
    result = dict(defaults)
    for key, value in overrides.items():
        if isinstance(result.get(key), dict) and isinstance(value, dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = value
    return result


def load_config(name: str, *, strict: bool = False, config_dir=None) -> dict:
    """Merge ``name.yaml.example`` with local ``name.yaml`` on each call.

    Missing local files are normal. Invalid files warn and fall back to the
    template, or raise ConfigError in strict mode (for execution/risk rules).
    Lists are replaced, allowing a local candidate pool to remove default items.
    """
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise ConfigError("Configuration name must be a simple file stem")
    directory = Path(config_dir) if config_dir is not None else CONFIG_DIR
    result = {}
    found = False
    for path in (directory / f"{name}.yaml.example", directory / f"{name}.yaml"):
        if not path.exists():
            continue
        try:
            value = _clean(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
            if not isinstance(value, dict):
                raise ConfigError("Configuration root must be a mapping")
            result = _merge(result, value)
            found = True
        except (OSError, ValueError, yaml.YAMLError) as exc:
            if strict:
                raise ConfigError(f"Unable to read configuration {path.name}") from exc
            _LOG.warning("Unable to read configuration %s; using available defaults", path.name)
    if strict and not found:
        raise ConfigError(f"Configuration {name} is unavailable")
    return result


def load_params() -> dict:
    """Compatibility entry point used by existing modules."""
    return load_config("params")


def resolve_cache_dir(base=None, *, environ=None) -> Path:
    """Resolve env > params > project data/cache, relative to the project root."""
    root = Path(base) if base is not None else BASE
    env = os.environ if environ is None else environ
    configured = env.get("LWQUANT_CACHE_DIR")
    if not configured:
        cfg = load_config("params", config_dir=root / "config" if base is not None else None)
        data = cfg.get("data") or {}
        configured = data.get("cache_dir") if isinstance(data, dict) else None
    path = Path(str(configured)).expanduser() if configured else Path("data/cache")
    return path if path.is_absolute() else root / path
