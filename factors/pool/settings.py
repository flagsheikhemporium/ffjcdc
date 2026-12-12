# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Read factor-pool configuration on demand, retaining legacy params overrides."""
from data.config import ConfigError, load_config, load_params


def _merge(defaults, overrides):
    result = dict(defaults)
    for key, value in overrides.items():
        if value is None:
            continue
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = value
    return result


def load_pool_config():
    cfg = load_config("factor_pool", strict=True)
    legacy = load_params().get("factor_pool") or {}
    if not isinstance(legacy, dict):
        raise ConfigError("params.factor_pool must be a mapping")
    return _merge(cfg, legacy)


def positive_number(cfg, key, *, integer=False):
    try:
        value = float(cfg[key])
        import math
        if not math.isfinite(value) or value <= 0 or (integer and not value.is_integer()):
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise ConfigError(f"factor_pool.{key} must be a positive {'integer' if integer else 'number'}") from exc
    return int(value) if integer else value


def score_status(score, cfg):
    import math
    try:
        active = float(cfg["thresholds"]["active"])
        candidate = float(cfg["thresholds"]["candidate"])
        if not all(math.isfinite(x) for x in (active, candidate, score)) or candidate > active:
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise ConfigError("factor_pool.thresholds must contain ordered finite candidate/active scores") from exc
    return "active" if score >= active else ("candidate" if score >= candidate else "retired")
