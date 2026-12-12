# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""API-facing catalogs read from configuration, shared with backend consumers."""
from data.config import load_config, ConfigError
import math


def pool_definitions():
    pools = load_config("ui_catalog").get("pools") or []
    return [dict(item) for item in pools if isinstance(item, dict) and item.get("key")]


def persona_definitions():
    personas = load_config("personas").get("personas") or {}
    if not isinstance(personas, dict):
        return {}
    return {key: dict(item) for key, item in personas.items() if isinstance(item, dict)}


def persona_names():
    return {key: item.get("name") or key for key, item in persona_definitions().items()}


def pool_names():
    return {item["key"]: item.get("name") or item.get("label") or item["key"]
            for item in pool_definitions()}


def research_display():
    """Display policy and the shared timing weights, sourced only from YAML."""
    cfg = load_config("research_display")
    return {key: value for key, value in cfg.items()
            if key in {"version", "factor_rating", "timing_dims", "style_colors", "tech_dims"}}


def timing_dimensions():
    dims = research_display().get("timing_dims")
    if not isinstance(dims, dict) or not dims:
        raise ConfigError("择时维度配置不可用：research_display.timing_dims")
    clean = {}
    for key, item in dims.items():
        if not isinstance(item, dict):
            raise ConfigError("择时维度必须包含 weight")
        weight = item.get("weight")
        if isinstance(weight, bool) or not isinstance(weight, (int, float)) or not math.isfinite(weight) or weight < 0:
            raise ConfigError("择时维度权重必须为非负有限数")
        clean[str(key)] = dict(item, weight=float(weight))
    if not math.isclose(sum(item["weight"] for item in clean.values()), 1.0, abs_tol=1e-9):
        raise ConfigError("择时维度权重之和必须为 1")
    return clean


def ui_catalog():
    cfg = load_config("ui_catalog")
    navigation = cfg.get("navigation") or {}
    if not isinstance(navigation, dict):
        navigation = {}
    clean_navigation = {}
    for section, entries in navigation.items():
        if not isinstance(entries, list):
            continue
        clean_navigation[section] = [dict(item) for item in entries if isinstance(item, dict)
                                     and str(item.get("url", "")).startswith("/")
                                     and not str(item.get("url", "")).startswith("//")]
    return {"ok": True, "navigation": clean_navigation,
            "pools": pool_definitions(), "actions": cfg.get("actions") or {},
            "page_labels": cfg.get("page_labels") or {}, "research_display": research_display()}
