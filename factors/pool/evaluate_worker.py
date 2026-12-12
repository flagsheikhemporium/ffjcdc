# free signals: https://194-242-56-10.sslip.io/m/gh
"""Isolated evaluator adapter: per-attempt reports and a structured result.

The existing evaluator's scoring formula is reused unchanged. Its batch report
must not overwrite the global report each time the scheduler evaluates one name.
"""
import argparse
import json
import math
import sys
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(BASE))

from factors.pool.settings import load_pool_config, positive_number


def evaluate(name, output_dir, sample_limit=None):
    from validation import factor_evaluator as evaluator

    cfg = load_pool_config()
    period = cfg.get("evaluation_period") or {}
    start, end = period.get("start"), period.get("end")
    if not start or not end or str(start) > str(end):
        raise ValueError("factor_pool.evaluation_period is missing or reversed")
    datetime.strptime(str(start), "%Y-%m-%d")
    datetime.strptime(str(end), "%Y-%m-%d")
    if sample_limit is not None:
        sample_limit = positive_number({"sample_limit": sample_limit}, "sample_limit", integer=True)
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    # This module runs in its own process. No mutation leaks into the scheduler.
    evaluator.OUT_DIR = output
    evaluator.START, evaluator.END = str(start), str(end)
    results = evaluator.evaluate_all(limit=sample_limit, factor_names=[name])
    metrics = results.get(name)
    if not isinstance(metrics, dict):
        raise ValueError(f"Evaluator returned no result for {name}")
    score = float(metrics["scorecard"]["score"])
    if not math.isfinite(score):
        raise ValueError(f"Evaluator returned non-finite score for {name}")
    result = {"factor": name, "evaluation_status": "ok", "score": score,
              "evaluated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
              "evaluation_period": {"start": str(start), "end": str(end)},
              "sample_limit": sample_limit, "metrics": metrics}
    (output / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return result


def main():
    parser = argparse.ArgumentParser(description="Isolated factor evaluation")
    parser.add_argument("--factor", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    evaluate(args.factor, args.output_dir, args.limit)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
