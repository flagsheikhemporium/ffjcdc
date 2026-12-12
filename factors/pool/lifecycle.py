# free signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""factors/pool/lifecycle.py — 因子池生命周期驱动（挖→抓→测 闭环调度）

职责：把因子池变成"动态变化"的活系统：
  1. 挖（ingest）   ：注册新候选因子（研究巡航发现 / EPU 族批量注册）
  2. 抓（fetch）    ：刷新因子数据（EPU 数据源更新、未来扩展更多源）
  3. 测（evaluate） ：按 kind 分流评估：
                        cross_sectional → validation/factor_evaluator（8 维体检）
                        time_series     → factors/pool/eval_ts（时序评估器）
  4. 决（adjudicate）：评分 → active/candidate/retired 状态流转；active 因子进入 monitoring
                      定期重评，漂移/失效 → retired
  5. 报（report）   ：因子池状态报告（report/factor_pool_report.md + .json）

接入：dev_auto run_update 每轮调用 evaluate_pool()（新候选评估 + active 因子巡检）；
      params.yaml factor_pool 段控制阈值。

用法：
  python factors/pool/lifecycle.py --register-epu   # 注册 EPU 因子族（6 个）
  python factors/pool/lifecycle.py --evaluate        # 测评全部候选/active 因子
  python factors/pool/lifecycle.py --report          # 出因子池报告
  python factors/pool/lifecycle.py --status          # 查看池状态
"""
import argparse
import json
import math
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(BASE))

from factors.pool.registry import FactorRegistry
from factors.pool.eval_ts import evaluate_time_series, market_monthly_returns
from factors.pool.settings import load_pool_config, positive_number, score_status

OUT_DIR = BASE / "report"


# ---------- 挖：注册 ----------
def register_epu_family(reg: FactorRegistry):
    """批量注册 EPU 政策因子族（元数据来自 factors/policy/epu_factors.EPU_FAMILY）"""
    from factors.policy.epu_factors import EPU_FAMILY
    n_new = n_exist = 0
    for name, meta in EPU_FAMILY.items():
        created = reg.register(
            name=name, family="政策", kind=meta["kind"], source=meta["source"],
            freq=meta["freq"], direction=1, note=meta["desc"])
        n_new += created
        n_exist += not created
    print(f"EPU 因子族注册完成: 新建 {n_new} / 已存在 {n_exist}")


# ---------- 抓：数据刷新 ----------
def fetch_policy_data():
    """刷新政策类因子数据（EPU FRED 全量重下，量小）"""
    from factors.policy.epu_fetcher import init_db, sync
    con = init_db()
    try:
        n = sync(con)
    finally:
        con.close()
    print(f"EPU 数据刷新: {n} 条")
    return n


# ---------- 测：评估 ----------
def _eval_time_series_factor(name: str) -> dict:
    from factors.policy.epu_factors import get_factor
    series = get_factor(name, start=load_pool_config().get("ts_eval_start"))
    mkt = market_monthly_returns()
    return evaluate_time_series(name, series, mkt)


def _tail(value, size):
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    return str(value or "")[-size:]


def _record_failure(reg, f, error, **diagnostics):
    """An attempt failure is not a new score and must not erase a prior score."""
    previous = f.get("last_eval_detail") or {}
    last_success = previous.get("last_success_at")
    if not last_success and previous.get("evaluation_status") == "ok":
        last_success = f.get("last_eval_at")
    detail = {"factor": f["name"], "kind": f["kind"], "evaluation_status": "failed",
              "error": str(error), "score_parsed": None, "retained_score": f.get("score"),
              "last_success_at": last_success, **diagnostics}
    reg.update_score(f["name"], f.get("score"), status=None, detail=detail)
    return detail


def evaluate_factor(reg: FactorRegistry, f: dict, sample_limit=None) -> dict:
    """单因子评估；只有成功退出且结构化结果有效时才更新评分/状态。"""
    diagnostics = {}
    try:
        cfg = load_pool_config()
        if f["kind"] == "time_series":
            res = _eval_time_series_factor(f["name"])
            score = float(res["score"])
            if not math.isfinite(score):
                raise ValueError("Evaluator returned a non-finite score")
            res.update(factor=f["name"], evaluation_status="ok", score_parsed=score,
                       last_success_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            reg.update_score(f["name"], score, status=res["status"], detail=res)
            return res
        timeout = positive_number(cfg, "evaluation_timeout_seconds")
        tail_chars = positive_number(cfg, "diagnostic_tail_chars", integer=True)
        if sample_limit is not None:
            sample_limit = positive_number({"sample_limit": sample_limit}, "sample_limit", integer=True)
        with tempfile.TemporaryDirectory(prefix="factor-eval-") as output:
            cmd = [sys.executable, "-X", "utf8", str(BASE / "factors/pool/evaluate_worker.py"),
                   "--factor", f["name"], "--output-dir", output]
            if sample_limit is not None:
                cmd += ["--limit", str(sample_limit)]
            try:
                r = subprocess.run(cmd, cwd=str(BASE), capture_output=True, text=True,
                                   timeout=timeout, encoding="utf-8", errors="replace")
            except subprocess.TimeoutExpired as exc:
                return _record_failure(reg, f, f"Evaluation timed out after {timeout:g}s",
                                       timed_out=True, stdout_tail=_tail(exc.stdout, tail_chars),
                                       stderr_tail=_tail(exc.stderr, tail_chars))
            diagnostics = {"returncode": r.returncode, "stdout_tail": _tail(r.stdout, tail_chars),
                           "stderr_tail": _tail(r.stderr, tail_chars)}
            if r.returncode != 0:
                return _record_failure(reg, f, f"Evaluator exited with code {r.returncode}", **diagnostics)
            res = json.loads((Path(output) / "result.json").read_text(encoding="utf-8"))
            if res.get("factor") != f["name"] or res.get("evaluation_status") != "ok":
                raise ValueError("Evaluator returned a missing or mismatched factor result")
            score = float(res["score"])
            if not math.isfinite(score):
                raise ValueError("Evaluator returned a non-finite score")
        detail = {**res, **diagnostics, "kind": f["kind"], "score_parsed": score,
                  "status": score_status(score, cfg),
                  "last_success_at": res.get("evaluated_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        reg.update_score(f["name"], score, status=detail["status"], detail=detail)
        return detail
    except Exception as exc:
        return _record_failure(reg, f, exc, **diagnostics)


def evaluate_pool(reg: FactorRegistry, only_candidate=False, limit=None, sample_limit=None) -> list:
    """测评 候选 + active（巡检）因子；locked 因子跳过；limit 用于日频有界评估。"""
    todo = reg.list_factors(status="candidate") if only_candidate else \
        [f for f in reg.list_factors() if f["status"] in ("candidate", "active", "monitoring")]
    skipped = [f["name"] for f in todo if f.get("locked")]
    todo = [f for f in todo if not f.get("locked")]
    try:
        from factors.factor_engine import FACTOR_FUNCS
        _evaluable = set(FACTOR_FUNCS)
        # 已明确标记“本地无实现”的横截面因子不再每天空跑；有实现后去掉标记即可恢复。
        todo = [f for f in todo if not (
            f.get("kind") == "cross_sectional" and f["name"] not in _evaluable
            and (f.get("last_eval_detail") or {}).get("evaluation_status") == "not_evaluable_local"
        )]
        todo.sort(key=lambda f: (f["name"] not in _evaluable, f.get("last_eval_at") or ""))
    except Exception:
        pass
    if limit is not None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("Evaluation limit must be a non-negative integer or None")
        todo = todo[:limit]
    print(f"待评估因子 {len(todo)} 个: {[f['name'] for f in todo]}" +
          (f"（跳过人工锁定 {len(skipped)} 个: {skipped}）" if skipped else ""))
    results = []
    for f in todo:
        print(f"\n=== 评估 {f['name']} ({f['kind']}) ===")
        try:
            res = evaluate_factor(reg, f, sample_limit=sample_limit)
            if res.get("evaluation_status") == "failed":
                print(f"  评估失败: {res.get('error')}")
            elif f["kind"] == "time_series":
                print(f"  得分 {res['score']} → {res['status']} | IC_h1={res['ic_h1']} t={res['t_h1']} gap={res['gap_hl']}")
            results.append(res)
        except Exception as e:
            print(f"  评估失败: {e}")
            results.append(_record_failure(reg, f, e))
    return results


# ---------- 报：报告 ----------
def write_report(reg: FactorRegistry, evaluate_results: list = None):
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    factors = reg.list_factors()
    stats = reg.stats()
    lines = [f"# 因子池报告 · {datetime.now():%Y-%m-%d %H:%M:%S}", "",
             f"**池规模**：{stats['total']} 个因子（{stats['by_kind']}）",
             f"**状态分布**：{stats['by_status']}", "",
             "## 活跃因子（active，可接入策略）", ""]
    for f in [x for x in factors if x["status"] == "active"]:
        lines.append(f"- **{f['name']}** [{f['kind']}] {f['source']} — score {f['score']}")
    lines += ["", "## 候选因子（candidate，观察中）", ""]
    for f in [x for x in factors if x["status"] == "candidate"]:
        lines.append(f"- {f['name']} [{f['kind']}] {f['source']} — score {f['score']}")
    lines += ["", "## 淘汰因子（retired）", ""]
    for f in [x for x in factors if x["status"] == "retired"]:
        lines.append(f"- {f['name']} — score {f['score']}（{f['note']}）")
    lines += ["", "---", "*因子池由 factors/pool/lifecycle.py 驱动（挖→抓→测→决→报），阈值见 params.yaml factor_pool 段*"]
    md_path = OUT_DIR / "factor_pool_report.md"
    md_path.write_text("\n".join(lines), encoding="utf-8")
    json_path = OUT_DIR / "factor_pool_report.json"
    json_path.write_text(json.dumps(
        {"ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "stats": stats,
         "factors": [{k: f[k] for k in ("name", "family", "kind", "status", "score", "source", "note",
                                          "last_eval_at", "last_eval_detail")} for f in factors]},
        ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"报告: {md_path}\n      {json_path}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="因子池生命周期")
    ap.add_argument("--register-epu", action="store_true")
    ap.add_argument("--fetch", action="store_true")
    ap.add_argument("--evaluate", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args()

    reg = FactorRegistry()
    if args.register_epu:
        register_epu_family(reg)
    if args.fetch:
        fetch_policy_data()
    if args.evaluate:
        evaluate_pool(reg)
    if args.report:
        write_report(reg)
    if args.status:
        for f in reg.list_factors():
            print(f"  [{f['status']:9}] {f['name']:<18} {f['kind']:<16} score={f['score']}")
