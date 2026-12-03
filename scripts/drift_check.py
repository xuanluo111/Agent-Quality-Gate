"""跨批次漂移核验（C10 供应商一致性 + C9/C11 质量趋势 + C25 换 Harness 实验）。

用途：拿一个基线批次和一个当前批次的 summary.json 做对照，回答三个问题——
1. 这两批到底能不能直接比？数据集换代（dataset_hash 变了）时比率不可同口径比较，
   必须先看代际，不能把换代当成“模型退步”。
2. 被测/裁判的供应商身份变没变？model_version 或 judge_model 变了就是 ISACA
   说的 Provider_Change：换了上游，分数波动得归因到供应商，而不是模型能力。
3. Strict / Standard 通过率的差异是不是统计显著？复用 dataset 里的两比例 z 检验，
   对两项指标做 Holm–Bonferroni 多重比较校正，并同时披露效应量、Wilson 噪声带与
   A/B/C 证据强度。只有校正后显著才触发漂移信号；原始显著被校正吃掉时明确标注。

``--swap-harness`` 走另一条问题：同一数据集、同一模型与裁判下，只有 scaffold
换了，逐案 Strict 判定会不会翻转。它读取两份 summary 同级的 results.jsonl，按 case_id
配对可信结论；缺指纹、历史产物、损坏指纹或非 scaffold 维度冲突一律失败关闭，
且绝不把当前指纹写回或回填历史产物。

本脚本完全离线：只读 JSON/JSONL、做算术，不调模型、不联网，因此可单测。

用法：
    python scripts/drift_check.py --baseline reports/runs/<runA>/summary.json \
                                   --current  reports/runs/<runB>/summary.json
    python scripts/drift_check.py ... --alpha 0.05 --json   # 机器可读输出
    python scripts/drift_check.py ... --swap-harness        # C25 判定翻转率
退出码：0=普通模式无显著劣化，或 swap-harness 归因成立；
1=显著劣化、供应商变化、跨代不可比，或 swap-harness 缺指纹／冲突／证据不足。
"""
import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.engine.dataset import (
    holm_adjust,
    noise_band_pp,
    significance_grade,
    two_proportion_effect_size,
    two_proportion_z_test,
    wilson_interval,
)
from src.engine.failure_class import ENVIRONMENT_FAILURE_CLASSES, UNKNOWN_FAIL_REASONS
from src.engine.harness import FINGERPRINT_VERSION, HARNESS_FIELDS
from src.models.schema import INFRA_FAIL_REASONS

# 判定“供应商身份”的字段：这些变了，分数差异要先归因到上游变更，而非模型能力。
PROVIDER_FIELDS = ("model", "model_version", "judge_model")
# C25 只能证明“换了 scaffold”；以下任何一项不同，都不能把判定翻转归因给 scaffold。
SWAP_IDENTITY_FIELDS = ("model", "model_version", "judge_model", "dataset_hash", "total_cases")
SWAP_NON_CAPABILITY_REASONS = frozenset(UNKNOWN_FAIL_REASONS) | frozenset(INFRA_FAIL_REASONS)
# 参与比率检验的口径 → (成功数字段, 分母字段)。分母用 total_cases，与 report 出 CI 一致。
RATE_METRICS = {"strict": ("strict_pass", "total_cases"), "standard": ("standard_pass", "total_cases")}


def _rate_field(summary: dict, metric: str, total_key: str) -> Tuple[int, int]:
    successes = int(summary.get(RATE_METRICS[metric][0], 0) or 0)
    total = int(summary.get(total_key, 0) or 0)
    return successes, total


def _is_sha256_digest(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 71
        and value.startswith("sha256:")
        and all(char in "0123456789abcdef" for char in value[7:])
    )


def _fingerprint_validation(summary: dict) -> dict:
    """返回指纹是否可用及五项摘要；缺失/版本不符/损坏均不猜、不补齐。"""
    fingerprint = summary.get("harness_fingerprint")
    if not isinstance(fingerprint, dict):
        return {"valid": False, "status": "missing", "reason": "缺失", "digests": {}}
    if fingerprint.get("schema_version") != FINGERPRINT_VERSION:
        return {"valid": False, "status": "unsupported", "reason": "版本不支持", "digests": {}}
    digests = {}
    for field in HARNESS_FIELDS:
        item = fingerprint.get(field)
        digest = item.get("digest") if isinstance(item, dict) else None
        if not _is_sha256_digest(digest):
            return {"valid": False, "status": "corrupt", "reason": "损坏", "digests": {}}
        digests[field] = digest
    return {"valid": True, "status": "valid", "reason": "完整", "digests": digests}


def _fingerprint_digests(summary: dict) -> dict:
    return _fingerprint_validation(summary)["digests"]


def _empty_decision_flip() -> dict:
    return {
        "paired_cases": 0,
        "strict_flip_count": 0,
        "strict_flip_rate": None,
        "strict_pass_to_fail": [],
        "strict_fail_to_pass": [],
        "standard_flip_count": 0,
        "baseline_comparable_cases": 0,
        "current_comparable_cases": 0,
        "excluded_baseline_cases": [],
        "excluded_current_cases": [],
        "cases": {},
    }


def _fingerprint_field_summary(baseline_status: dict, current_status: dict) -> dict:
    result = {}
    for field in HARNESS_FIELDS:
        base = baseline_status["digests"].get(field)
        current = current_status["digests"].get(field)
        result[field] = {
            "baseline": base,
            "current": current,
            "changed": bool(base and current and base != current),
        }
    return result


def _missing_identity_value(value) -> bool:
    return value is None or value == ""


def _identity_changes(baseline: dict, current: dict) -> tuple[list, list]:
    changes = []
    issues = []
    for field in SWAP_IDENTITY_FIELDS:
        base_value = baseline.get(field)
        current_value = current.get(field)
        if _missing_identity_value(base_value):
            issues.append(f"baseline.{field} 缺失：无法确认 swap-harness 使用同一批 case／模型／裁判")
        if _missing_identity_value(current_value):
            issues.append(f"current.{field} 缺失：无法确认 swap-harness 使用同一批 case／模型／裁判")
        if _missing_identity_value(base_value) or _missing_identity_value(current_value):
            continue
        if base_value != current_value:
            changes.append({"field": field, "baseline": base_value, "current": current_value})
    return changes, issues


def _is_comparable_case(result: dict) -> bool:
    """只配对真正测到且判定可信的样本；环境失效不能被冒充成 harness 造成的翻转。"""
    if result.get("data_valid") is not True:
        return False
    if result.get("judge_layer") == "harness" or result.get("is_fallback") is True:
        return False
    if result.get("judge_failure_class"):
        return False
    if str(result.get("failure_class") or "") in ENVIRONMENT_FAILURE_CLASSES:
        return False
    if str(result.get("fail_reason") or "") in SWAP_NON_CAPABILITY_REASONS:
        return False
    return True


def _load_case_verdicts(results_path, summary_payload: dict, label: str) -> tuple[dict, set, list]:
    path = Path(results_path) if results_path is not None else None
    if path is None or not path.is_file():
        return {}, set(), [f"{label} 缺少 results.jsonl：swap-harness 需要逐案结论，不能用聚合通过率回填判定翻转率"]
    verdicts = {}
    case_ids = set()
    issues = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return {}, set(), [f"{label} results.jsonl 无法读取：{exc}"]

    expected_run = str(summary_payload.get("run_id") or "")
    expected_model = str(summary_payload.get("model") or "")
    for line_number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            issues.append(f"{label} results.jsonl 第 {line_number} 行是非法 JSON，失败关闭")
            continue
        result = row.get("result") if isinstance(row, dict) else None
        if not isinstance(result, dict):
            issues.append(f"{label} results.jsonl 第 {line_number} 行缺少 result 对象，失败关闭")
            continue
        case_id = result.get("case_id")
        if not isinstance(case_id, str) or not case_id.strip():
            issues.append(f"{label} results.jsonl 第 {line_number} 行缺少 case_id，失败关闭")
            continue
        case_id = case_id.strip()
        if case_id in case_ids:
            issues.append(f"{label} results.jsonl 的用例 {case_id} 重复，无法唯一配对判定")
            continue
        strict = result.get("strict_passed")
        standard = result.get("passed")
        if not isinstance(strict, bool) or not isinstance(standard, bool):
            issues.append(f"{label} results.jsonl 的用例 {case_id} 缺少布尔型 strict_passed／passed")
            continue
        if expected_run and str(result.get("run_id") or "") != expected_run:
            issues.append(
                f"{label} results.jsonl 的用例 {case_id} run_id={result.get('run_id')!r}，"
                f"与 summary.run_id={expected_run!r} 不一致"
            )
        if expected_model and str(result.get("model") or "") != expected_model:
            issues.append(
                f"{label} results.jsonl 的用例 {case_id} model={result.get('model')!r}，"
                f"与 summary.model={expected_model!r} 不一致"
            )
        case_ids.add(case_id)
        if _is_comparable_case(result):
            verdicts[case_id] = {"strict": strict, "standard": standard}

    total = summary_payload.get("total_cases")
    if not isinstance(total, int) or isinstance(total, bool) or total <= 0:
        issues.append(f"{label} summary.total_cases 必须是正整数，无法核验逐案结果是否完整")
    elif len(case_ids) != total:
        issues.append(
            f"{label} results.jsonl 只有 {len(case_ids)} 个唯一 case_id，"
            f"与 summary.total_cases={total} 不一致；拒绝用聚合数字回填"
        )
    return verdicts, case_ids, issues


def _compute_decision_flips(
    baseline_verdicts: dict,
    baseline_case_ids: set,
    current_verdicts: dict,
    current_case_ids: set,
) -> dict:
    paired = sorted(set(baseline_verdicts) & set(current_verdicts))
    pass_to_fail = []
    fail_to_pass = []
    standard_flips = 0
    cases = {}
    for case_id in paired:
        base = baseline_verdicts[case_id]
        current = current_verdicts[case_id]
        strict_flipped = base["strict"] != current["strict"]
        standard_flipped = base["standard"] != current["standard"]
        if strict_flipped:
            (pass_to_fail if base["strict"] else fail_to_pass).append(case_id)
        if standard_flipped:
            standard_flips += 1
        cases[case_id] = {
            "baseline": dict(base),
            "current": dict(current),
            "strict_flipped": strict_flipped,
            "standard_flipped": standard_flipped,
        }
    flip_count = len(pass_to_fail) + len(fail_to_pass)
    return {
        "paired_cases": len(paired),
        "strict_flip_count": flip_count,
        "strict_flip_rate": round(100 * flip_count / len(paired), 2) if paired else None,
        "strict_pass_to_fail": pass_to_fail,
        "strict_fail_to_pass": fail_to_pass,
        "standard_flip_count": standard_flips,
        "baseline_comparable_cases": len(baseline_verdicts),
        "current_comparable_cases": len(current_verdicts),
        "excluded_baseline_cases": sorted(baseline_case_ids - set(baseline_verdicts)),
        "excluded_current_cases": sorted(current_case_ids - set(current_verdicts)),
        "cases": cases,
    }


def swap_compare(
    baseline: dict,
    current: dict,
    *,
    baseline_results=None,
    current_results=None,
) -> dict:
    """C25：只在五项 C08 指纹中 scaffold 单独变化时计算同案 Strict 判定翻转率。"""
    issues = []
    base_status = _fingerprint_validation(baseline)
    current_status = _fingerprint_validation(current)
    missing_fingerprint = []
    for label, status in (("baseline", base_status), ("current", current_status)):
        if status["valid"]:
            continue
        if status["status"] == "missing":
            missing_fingerprint.append(label)
            issues.append(f"{label} harness 指纹缺失：历史产物无法确认运行期 harness，不得回填")
        else:
            issues.append(
                f"{label} harness 指纹{status['reason']}：无法证明本轮运行口径，swap-harness 失败关闭"
            )

    fingerprint_summary = _fingerprint_field_summary(base_status, current_status)
    changed_fields = [field for field in HARNESS_FIELDS if fingerprint_summary[field]["changed"]]
    non_scaffold_conflicts = [field for field in changed_fields if field != "scaffold"]
    if base_status["valid"] and current_status["valid"]:
        if "scaffold" not in changed_fields:
            issues.append("两侧 scaffold 指纹一致：这不是换脚手架实验")
        if non_scaffold_conflicts:
            issues.append(
                "换 Harness 实验混杂了非 scaffold 维度："
                + "、".join(non_scaffold_conflicts)
                + "；判定翻转不能归因于 scaffold"
            )

    identity_changes, identity_issues = _identity_changes(baseline, current)
    issues.extend(identity_issues)
    for change in identity_changes:
        issues.append(
            f"{change['field']} 不一致：{change['baseline']} → {change['current']}；"
            "不是同 case／同模型／同裁判，swap-harness 失败关闭"
        )

    decision_flip = _empty_decision_flip()
    if not issues:
        base_verdicts, base_ids, base_issues = _load_case_verdicts(
            baseline_results, baseline, "baseline"
        )
        cur_verdicts, cur_ids, cur_issues = _load_case_verdicts(
            current_results, current, "current"
        )
        issues.extend(base_issues)
        issues.extend(cur_issues)
        if not issues:
            if base_ids != cur_ids:
                only_base = sorted(base_ids - cur_ids)
                only_current = sorted(cur_ids - base_ids)
                issues.append(
                    f"两侧 results.jsonl 的用例集合不一致：基线独有 {only_base or '-'}，"
                    f"当前独有 {only_current or '-'}"
                )
            if not set(base_verdicts) & set(cur_verdicts):
                issues.append("两侧没有可配对的可信判定：无法计算 swap-harness 翻转率")
            else:
                decision_flip = _compute_decision_flips(base_verdicts, base_ids, cur_verdicts, cur_ids)

    if issues:
        verdict = "缺少 Harness 指纹，失败关闭" if missing_fingerprint else "Harness 冲突，失败关闭"
    else:
        verdict = "同案判定未翻转" if decision_flip["strict_flip_count"] == 0 else "同案判定可翻转"

    return {
        "mode": "swap-harness",
        "attribution_valid": not issues,
        "failure_reasons": issues,
        "fingerprint_summary": fingerprint_summary,
        "fingerprint_changes": changed_fields,
        "non_scaffold_conflicts": non_scaffold_conflicts,
        "identity_changes": identity_changes,
        "decision_flip": decision_flip,
        "verdict": verdict,
        "action_required": bool(issues),
        "backfilled_fingerprints": False,
    }


def compare(baseline: dict, current: dict, alpha: float = 0.05) -> dict:
    """纯函数：给两份摘要，出结构化漂移报告（便于单测，不碰文件系统）。"""
    signals = []

    # 1) 可比较性：数据集换代 = 不可同口径直接比。
    base_hash, cur_hash = baseline.get("dataset_hash"), current.get("dataset_hash")
    comparable = bool(base_hash) and base_hash == cur_hash
    generation_breakpoint = bool(base_hash) and bool(cur_hash) and base_hash != cur_hash
    if generation_breakpoint:
        signals.append(
            f"数据集换代：{str(base_hash)[:12]}… → {str(cur_hash)[:12]}…，"
            "通过率不可直接比较，请先按换代流程判读"
        )

    # 2) C08 harness 指纹：任一侧缺失、损坏或版本不支持都不能冒充同口径。
    base_fp, cur_fp = _fingerprint_digests(baseline), _fingerprint_digests(current)
    fingerprint_changes = [
        {"field": field, "baseline": base_fp.get(field), "current": cur_fp.get(field)}
        for field in HARNESS_FIELDS
        if base_fp.get(field) != cur_fp.get(field)
    ]
    fingerprint_stale = not base_fp or not cur_fp or bool(fingerprint_changes)
    if fingerprint_stale:
        comparable = False
        if not base_fp or not cur_fp:
            signals.append("Harness 指纹缺失或损坏：无法确认两批使用同一运行期 harness，标为 stale")
        else:
            fields = "、".join(item["field"] for item in fingerprint_changes)
            signals.append(f"Harness 指纹不一致（{fields}）：两批不是同一运行口径，标为 stale")

    # 3) 供应商身份变化（Provider_Change）。
    provider_changes = []
    for field in PROVIDER_FIELDS:
        base_val, cur_val = baseline.get(field, ""), current.get(field, "")
        if base_val and cur_val and base_val != cur_val:
            provider_changes.append({"field": field, "baseline": base_val, "current": cur_val})
            signals.append(f"供应商变更：{field} {base_val} → {cur_val}（分数波动须先归因上游）")

    # 3) 比率显著漂移。换代时仍算，但在报告里标注“仅供参考、跨代不可直接采信”。
    tests = {}
    for metric, (_succ_key, total_key) in RATE_METRICS.items():
        s_b, n_b = _rate_field(baseline, metric, total_key)
        s_c, n_c = _rate_field(current, metric, total_key)
        z, p_raw = two_proportion_z_test(s_b, n_b, s_c, n_c)
        tests[metric] = {
            "s_b": s_b,
            "n_b": n_b,
            "s_c": s_c,
            "n_c": n_c,
            "rate_b": round(100 * s_b / n_b, 2) if n_b else 0.0,
            "rate_c": round(100 * s_c / n_c, 2) if n_c else 0.0,
            "ci_b": wilson_interval(s_b, n_b),
            "ci_c": wilson_interval(s_c, n_c),
            "z": z,
            "p_raw": p_raw,
        }

    # 校正必须在未舍入的 p 上算；p 保留为原始 p 的兼容字段，判定只消费 p_holm。
    adjusted_ps = holm_adjust([test["p_raw"] for test in tests.values()])
    metrics = {}
    strict_regression = False
    for (metric, test), p_holm in zip(tests.items(), adjusted_ps):
        s_b, n_b, s_c, n_c = test["s_b"], test["n_b"], test["s_c"], test["n_c"]
        rate_b, rate_c, p_raw = test["rate_b"], test["rate_c"], test["p_raw"]
        significant = p_holm < alpha and comparable
        direction = "down" if rate_c < rate_b else "up" if rate_c > rate_b else "flat"
        effect_pp, cohen_h = two_proportion_effect_size(s_b, n_b, s_c, n_c)
        band = noise_band_pp(s_b, n_b, s_c, n_c)
        grade = significance_grade(p_raw, p_holm, effect_pp, band, alpha=alpha)
        correction_flipped = p_raw < alpha <= p_holm
        metrics[metric] = {
            "baseline_rate": rate_b,
            "current_rate": rate_c,
            "delta": round(rate_c - rate_b, 2),
            "baseline_ci": [round(test["ci_b"][0], 2), round(test["ci_b"][1], 2)],
            "current_ci": [round(test["ci_c"][0], 2), round(test["ci_c"][1], 2)],
            "z": round(test["z"], 3),
            "p": round(p_raw, 4),
            "p_raw": round(p_raw, 4),
            "p_holm": round(p_holm, 4),
            "effect_size_pp": round(effect_pp, 4),
            "cohen_h": round(cohen_h, 4),
            "noise_band_pp": round(band, 4),
            "grade": grade,
            "correction_flipped": correction_flipped,
            "significant": significant,
            "direction": direction,
        }
        if significant and direction == "down":
            strict_regression = True
            signals.append(
                f"{metric} 显著劣化：{rate_b}% → {rate_c}%"
                f"（Δ{rate_c - rate_b:.2f}pp，p_holm={p_holm:.4f}，强度 {grade}）"
            )
        elif significant and direction == "up":
            signals.append(
                f"{metric} 显著改善：{rate_b}% → {rate_c}%"
                f"（Δ{rate_c - rate_b:+.2f}pp，p_holm={p_holm:.4f}，强度 {grade}）"
            )
        elif correction_flipped:
            signals.append(
                f"{metric} 原始 p 显著但 Holm 校正后未证实："
                f"p_raw={p_raw:.4f}，p_holm={p_holm:.4f}；仅作线索，不触发漂移处置"
            )

    verdict = _verdict(comparable, generation_breakpoint, provider_changes, strict_regression, metrics, fingerprint_stale)
    return {
        "comparable": comparable,
        "fingerprint_stale": fingerprint_stale,
        "fingerprint_changes": fingerprint_changes,
        "generation_breakpoint": generation_breakpoint,
        "provider_changes": provider_changes,
        "metrics": metrics,
        "alpha": alpha,
        "correction_method": "holm_bonferroni",
        "comparison_count": len(metrics),
        "verdict": verdict,
        "signals": signals,
        "action_required": (
            strict_regression or bool(provider_changes) or generation_breakpoint or fingerprint_stale
        ),
    }


def _verdict(comparable, breakpoint_, provider_changes, regression, metrics, fingerprint_stale) -> str:
    if not comparable:
        if breakpoint_:
            return "跨代不可比"
        if fingerprint_stale:
            return "Harness 指纹缺失或不一致（stale）"
        return "缺少 dataset_hash，无法确认可比性"
    if regression:
        return "显著劣化"
    if provider_changes:
        return "供应商变更"
    strict = metrics.get("strict", {})
    if strict.get("significant") and strict.get("direction") == "up":
        return "显著改善"
    return "统计稳定"


def load_summary(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="跨批次漂移核验（离线，复用 z 检验）")
    parser.add_argument("--baseline", required=True, help="基线批次 summary.json")
    parser.add_argument("--current", required=True, help="当前批次 summary.json")
    parser.add_argument("--alpha", type=float, default=0.05, help="显著性水平，默认 0.05")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    parser.add_argument(
        "--swap-harness",
        action="store_true",
        help="C25：同 case／同模型只换 scaffold，读取逐案 results.jsonl 计算 Strict 判定翻转率",
    )
    parser.add_argument("--baseline-results", help="可选：基线 results.jsonl；默认取 --baseline 同级文件")
    parser.add_argument("--current-results", help="可选：当前 results.jsonl；默认取 --current 同级文件")
    args = parser.parse_args(argv)

    baseline = load_summary(args.baseline)
    current = load_summary(args.current)

    if args.swap_harness:
        baseline_results = args.baseline_results or str(Path(args.baseline).with_name("results.jsonl"))
        current_results = args.current_results or str(Path(args.current).with_name("results.jsonl"))
        report = swap_compare(
            baseline,
            current,
            baseline_results=baseline_results,
            current_results=current_results,
        )
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            flip = report["decision_flip"]
            rate = "—" if flip["strict_flip_rate"] is None else f"{flip['strict_flip_rate']:.2f}%"
            scaffold_changed = report["fingerprint_summary"].get("scaffold", {}).get("changed")
            print(
                f"换 Harness 实验 | {baseline.get('run_id', '?')} → {current.get('run_id', '?')} | "
                f"结论：{report['verdict']}"
            )
            print(
                f"  归因：{'成立' if report['attribution_valid'] else '失败关闭'} | "
                f"scaffold 变化：{scaffold_changed} | 可信配对：{flip['paired_cases']} | "
                f"Strict 翻转：{flip['strict_flip_count']}（{rate}）"
            )
            if report["attribution_valid"]:
                print(f"  pass→fail：{', '.join(flip['strict_pass_to_fail']) or '-'}")
                print(f"  fail→pass：{', '.join(flip['strict_fail_to_pass']) or '-'}")
            for line in report["failure_reasons"]:
                print(f"  ! {line}")
        return 1 if report["action_required"] else 0

    report = compare(baseline, current, alpha=args.alpha)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(
            f"漂移核验 | {baseline.get('run_id', '?')} → {current.get('run_id', '?')} | "
            f"结论：{report['verdict']}（α={args.alpha}）"
        )
        print(f"  可比较：{report['comparable']} | 换代：{report['generation_breakpoint']}")
        for metric, data in report["metrics"].items():
            print(
                f"  [{metric}] {data['baseline_rate']}% → {data['current_rate']}% "
                f"Δ{data['delta']:+.2f}pp z={data['z']} "
                f"p_raw={data['p_raw']} p_holm={data['p_holm']} "
                f"效应={data['effect_size_pp']:+.2f}pp 噪声带={data['noise_band_pp']:.2f}pp "
                f"强度={data['grade']} {'显著' if data['significant'] else '不显著'}"
            )
        for line in report["signals"]:
            print(f"  ! {line}")
        if not report["signals"]:
            print("  （无显著信号）")

    return 1 if report["action_required"] else 0


if __name__ == "__main__":
    sys.exit(main())
