# free signals: https://194-242-56-10.sslip.io/m/gh
"""L2 候选及审批状态的唯一聚合入口；只读文件，不生成推荐。"""
from pathlib import Path

from data.artifacts import latest_artifact, read_artifact


def latest_decisions(base):
    """按持久化事件顺序归并；undo/drop必须覆盖之前的buy。"""
    path = latest_artifact(Path(base) / "logs", "deck_decisions_*.json", "deck_decisions.json")
    if path is None:
        return {}
    records = read_artifact(path)
    if not isinstance(records, list) or any(not isinstance(row, dict) for row in records):
        raise ValueError("审批历史必须为对象数组")
    latest = {}
    for row in records:
        code = str(row.get("code") or "").strip().upper()
        if code and row.get("action") in ("buy", "drop", "undo"):
            latest[code] = dict(row, code=code)
    return latest


def decision_cards(base):
    """返回长线优先去重的 L2 卡片，以及来源/读取错误。撤回保留事件。"""
    base = Path(base)
    statuses, cards, seen, sources, errors = {}, [], set(), {}, []
    path = latest_artifact(base / "logs", "deck_decisions_*.json", "deck_decisions.json")
    if path:
        try:
            statuses = {code: row["action"] for code, row in latest_decisions(base).items()}
            sources["decisions"] = path.name
        except (OSError, ValueError, TypeError) as exc:
            errors.append(f"审批历史不可读：{exc}")
    for src, pattern, fixed, key in (
        ("pitch_long", "pitch_v2_*.json", "pitch_v2.json", "pitch"),
        ("tech_short", "tech_pitch_*.json", "tech_pitch.json", "entries"),
    ):
        path = latest_artifact(base / "logs", pattern, fixed)
        if not path:
            continue
        sources[src] = path.name
        try:
            payload = read_artifact(path)
            if not isinstance(payload, dict) or not isinstance(payload.get(key, []), list):
                raise ValueError("候选产物结构错误")
            for item in payload.get(key, []):
                if isinstance(item, str):
                    item = {"code": item}
                if not isinstance(item, dict):
                    continue
                code = str(item.get("code") or "").strip().upper()
                if not code or code in seen:
                    continue
                seen.add(code)
                card = dict(item)
                card.update(code=code, src=src,
                            source_date=payload.get("date") or payload.get("pool_date"),
                            status={"buy": "已买入", "drop": "已放弃"}.get(statuses.get(code), "待审批"))
                card.setdefault("name", code)
                card.setdefault("otype", None)
                card.setdefault("score", None)
                cards.append(card)
        except (OSError, ValueError, TypeError) as exc:
            errors.append(f"{path.name} 不可读：{exc}")
    return {"cards": cards, "sources": sources, "errors": errors}
