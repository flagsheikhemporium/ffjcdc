"""审批门控的只读快照。UI 及 POST /api/decide 共用，异常时禁止买入。"""
import math
from datetime import date
from pathlib import Path
from time import perf_counter

from data.config import load_config
from strategy.decision_cards import decision_cards, latest_artifact, read_artifact

BASE = Path(__file__).resolve().parent.parent


def _number(value):
    if isinstance(value, bool):
        raise ValueError("评分不能为布尔值")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("评分必须为有限数值")
    return result


def decision_context(base=None, now=None, freshness=None, signal_override=None):
    """数据新鲜度、审计、择时、L2 来源一起验证；不写库/不重跑策略。"""
    started = previous = perf_counter()
    stages = {}

    def checkpoint(name):
        nonlocal previous
        current = perf_counter()
        stages[name] = round((current - previous) * 1000, 4)
        previous = current

    base = Path(base or BASE)
    try:
        cfg = load_config("decision_gate", strict=True)
    except ValueError:
        cfg = {}
    checkpoint('configuration')
    gathered = decision_cards(base)
    errors = list(gathered["errors"])
    checkpoint('decision_cards')
    risk_policy = {}
    try:
        from risk.stock_risk import risk_policy as current_risk_policy
        risk_policy = current_risk_policy()
    except (ValueError, KeyError, TypeError, OSError):
        errors.append("风险规则配置不可用")
    checkpoint('risk_policy')
    sources = dict(gathered["sources"])
    timing, signal = {}, {}
    if freshness is None:
        from data.cache import CACHE_DIR
        from data.pipeline_runtime import data_freshness
        freshness = data_freshness(CACHE_DIR / "bars.db", now=now)
    if not freshness.get("ok"):
        errors.append(freshness.get("reason") or "行情数据不新鲜")
    checkpoint('data_freshness')
    for key, pattern, fixed in (("timing", "timing_system_*.json", "timing_system.json"),
                                ("signal", "daily_signal_*.json", "daily_signal.json")):
        path = latest_artifact(base / "output", pattern, fixed)
        try:
            value = signal_override if key == "signal" and signal_override is not None else read_artifact(path)
            if not isinstance(value, dict):
                raise ValueError("产物必须为对象")
            sources[key] = "in_memory" if key == "signal" and signal_override is not None else path.name
            if key == "timing":
                timing = value
            else:
                signal = value
            day = date.fromisoformat(str(value.get("date")))
            expected = date.fromisoformat(str(freshness.get("expected_date")))
            if day < expected or day > expected:
                errors.append(f"{key} 数据日 {day} 与应有交易日 {expected} 不一致")
        except (OSError, ValueError, TypeError) as exc:
            errors.append(f"{key} 不可用：{exc}")
    checkpoint('timing_and_signal')
    score = None
    defensive = True
    try:
        score = _number(timing.get("score"))
        defensive = score < _number(cfg.get("defensive_score"))
        levels = cfg.get("timing_levels")
        if not isinstance(levels, dict) or levels.get(timing.get("level")) is not True:
            errors.append("当前择时档位不允许买入或档位未知")
    except (ValueError, TypeError):
        errors.append("择时评分/门控配置缺失或异常")
    audit_gate = signal.get("gate") if isinstance(signal.get("gate"), dict) else {}
    if audit_gate.get("ok") is not True:
        errors.append("数据审计未放行：" + str(audit_gate.get("reason") or "审计结果缺失"))
    if cfg.get("require_full_regime", True) and signal.get("regime_level") != "full":
        errors.append("当前仓位档位只减不加")
    allowed = not errors
    by_code = {}
    blocked_types = cfg.get("defensive_blocked_types")
    if not isinstance(blocked_types, list):
        allowed = False
        errors.append("防守类型门控配置缺失")
        blocked_types = []
    checkpoint('global_gate')
    for card in gathered["cards"]:
        card_errors = list(errors)
        if card.get("source_date") != freshness.get("expected_date"):
            card_errors.append("L2 候选数据日不新鲜或缺失")
        if defensive and card.get("otype") in blocked_types:
            card_errors.append("防守期禁止审批该机会类型")
        risk_level = card.get("risk_level")
        evidence = card.get("risk_evidence") if isinstance(card.get("risk_evidence"), dict) else {}
        risk_levels = cfg.get("allowed_risk_levels")
        if risk_level == "BLOCK":
            card_errors.append("个股风险 BLOCK 一票否决")
        elif not isinstance(risk_levels, list) or risk_level not in risk_levels:
            card_errors.append("个股风险状态缺失、未知或未放行")
        if cfg.get("require_risk_evidence", True):
            if (evidence.get("as_of") != freshness.get("expected_date")
                    or evidence.get("code") != card["code"]
                    or evidence.get("status") != "available"
                    or any(evidence.get(key) != value for key, value in risk_policy.items())
                    or not evidence.get("source")):
                card_errors.append("个股风险证据缺失、过期或规则版本不一致")
            try:
                announced = date.fromisoformat(str(evidence.get("ann_date")))
                period = date.fromisoformat(str(evidence.get("period")))
                expected = date.fromisoformat(str(freshness.get("expected_date")))
                if not period < announced <= expected:
                    raise ValueError("无效公告日期")
            except (TypeError, ValueError):
                card_errors.append("个股风险缺少可靠的已公告财务证据")
        by_code[card["code"]] = {"allow_buy": allowed and not card_errors,
                                 "reason": "；".join(dict.fromkeys(card_errors)),
                                 "otype": card.get("otype"), "source_date": card.get("source_date"),
                                 "risk_level": risk_level, "risk_evidence": evidence,
                                 "risk_flags": card.get("risk_flags") or []}
    checkpoint('candidate_risk')
    result = {"ok": True, "allow_buy": allowed, "defensive": defensive,
            "reason": "；".join(dict.fromkeys(errors)), "timing": timing,
            "score": score, "data_date": freshness.get("data_date"),
            "expected_date": freshness.get("expected_date"), "freshness": freshness,
            "sources": sources, "risk_policy": risk_policy,
            "by_code": by_code, "candidates": gathered["cards"]}
    checkpoint('response_assembly')
    result['performance'] = {'version': 'decision-context-v1',
                             'total_ms': round((perf_counter() - started) * 1000, 4),
                             'stages_ms': stages, 'candidate_count': len(gathered['cards'])}
    return result


def check_buy(code, **kwargs):
    context = decision_context(**kwargs)
    verdict = context["by_code"].get(str(code or "").strip().upper())
    if verdict is None:
        return False, "标的不在当前 L2 决策卡候选中", context
    return bool(context["allow_buy"] and verdict["allow_buy"]), verdict["reason"] or context["reason"], context
