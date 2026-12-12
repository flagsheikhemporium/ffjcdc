# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""Legacy parameter imports; values are read from factor_risk YAML on demand.

Historical F1 values retain their provenance date. They are not current health
measurements; factor_risk only uses them when the evidence dates permit it.
"""
from data.config import load_config


def __getattr__(name):
    cfg = load_config("factor_risk", strict=True)
    if name == "STRONG_TABLE":
        return cfg["historical_parameters"]["table"]
    if name == "EXPRESS_BANNED":
        return set(cfg["express_banned"])
    threshold_keys = {"MIN_N_DAYS": "minimum_n_days", "MIN_WIN_RATE": "minimum_win_rate",
                      "MAX_CROWD_PROXY": "maximum_crowding"}
    if name in threshold_keys:
        return cfg["thresholds"][threshold_keys[name]]
    raise AttributeError(name)
