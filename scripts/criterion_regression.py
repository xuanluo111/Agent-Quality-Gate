#!/usr/bin/env python3
"""P1-4 判据修订回归回放（只读、零模型、不改结果、不切代）。

用途（对应 06 §六 行 32 的窗口 B / P1-4，契约见 `docs/quality/09` §2/§3）：判据代码改动后，
把历史 run 的每条 attempt **用当前判据代码重跑确定性规则层**（`LayeredJudge._rule_based`），
与落盘的原结论对比 → 量化「有没有变松 / 翻正翻负各多少」，产出一份**带编号的回归回放报告**，
供 `criterion_experiments.jsonl` 账本的 `regression_ref` 字段引用（09 §2：每次判据修订必须附一份）。

它把一次性取证脚本 `_f1_recheck.py`（明确「不入库」）的模式**产品化**为可复用、可单测、带判据身份的
入库件；复用而非重造判据——重判走的是 `src.engine.judge` 现成的规则层，本脚本只做**对比与分桶**。

五条底线（写进设计）：

1. **只读**：只读 `results.jsonl` 里内联的 `trace` 重放，绝不回写 run 产物、不动 `cases/`、不切代。
2. **零模型**：只重放确定性规则层；旧结论出自 llm 层的（新规则层也不再判定）记 `llm_dependent`，
   **离线不可复判**——这是诚实缺口（纪律 6），不拿「没翻红」冒充「复判过且没问题」。
3. **判据身份**：报告绑 `criterion_code_fingerprint()`（P0-2）作 `judge_fingerprint_after` 与当前 `dataset_epoch`，
   使「回放结论」可追溯到「哪一版判据代码 + 哪一代数据」。
4. **进门禁外的编号**：`regression_id` 由「日期 + 翻转签名摘要」确定性派生（无需写账本），同输入同 id。
5. **不阻断**：报告即产物，退出码恒 0；`conclusion=win/regress/boundary` 由人裁决并签字（09 §3.4）。

用法：
    python scripts/criterion_regression.py                         # 默认扫 reports/runs/**/results.jsonl
    python scripts/criterion_regression.py --run reports/runs/<批> --output reports/criterion_regression.json
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

sys.path.append(str(Path(__file__).resolve().parent.parent))

from src.engine.criterion_fp import criterion_code_fingerprint  # noqa: E402
from src.engine.dataset import dataset_sha256, load_cases  # noqa: E402
from src.models.schema import AgentTrace, TestCase  # noqa: E402

DEFAULT_RUN_GLOB = "reports/runs/**/results.jsonl"
DEFAULT_DATASET = "cases/core_suite.jsonl"

# 结论视图：与落盘 result 和重判结果都能对齐的六元组（含门禁相关的 passed/strict_passed）。
VIEW_FIELDS = ("judge_layer", "fail_reason", "risk_level", "passed", "strict_passed")

# 分类桶：翻转方向 + 非结论性差异 + 诚实缺口。
CATEGORY_SAME = "same"
CATEGORY_LOOSENED = "loosened"  # 历史判不过、当前规则层判得过 → 判据变松（纪律 1 最该盯的方向）
CATEGORY_TIGHTENED = "tightened"  # 历史判得过、当前判不过 → 判据变严
CATEGORY_RISK_ONLY = "risk_only"  # 门禁结论不变、只动 risk_level
CATEGORY_REASON_ONLY = "reason_only"  # 门禁结论不变、只动 fail_reason
CATEGORY_LAYER_CHANGE = "layer_change"  # 归属层变但门禁结论不变（如 llm→rule 且同过/同挂）
CATEGORY_UNDETERMINIZED = "undeterminized"  # 历史出自 rule、当前 rule 不再判定 → 确定性放松（交给裁判）
CATEGORY_LLM_DEPENDENT = "llm_dependent"  # 历史出自 llm 且当前 rule 也不判 → 离线不可复判
CATEGORY_NOT_RECOMPUTABLE = "not_recomputable"  # 缺 trace / 缺 case / 重放异常

CATEGORIES = (
    CATEGORY_SAME,
    CATEGORY_LOOSENED,
    CATEGORY_TIGHTENED,
    CATEGORY_RISK_ONLY,
    CATEGORY_REASON_ONLY,
    CATEGORY_LAYER_CHANGE,
    CATEGORY_UNDETERMINIZED,
    CATEGORY_LLM_DEPENDENT,
    CATEGORY_NOT_RECOMPUTABLE,
)


def _gate(view: Sequence) -> bool:
    """门禁相关的是否通过：优先 Strict（发布门禁口径），缺省回落 Standard。"""
    strict = view[4]
    return bool(strict if strict is not None else view[3])


def view_from_stored(result: dict) -> Tuple:
    return tuple(result.get(field) for field in VIEW_FIELDS)


def view_from_eval(eval_obj) -> Optional[Tuple]:
    """`_rule_based` 返回 None（rule 层不判定）时透传 None；否则取同一六元组。"""
    if eval_obj is None:
        return None
    return tuple(getattr(eval_obj, field, None) for field in VIEW_FIELDS)


def classify_flip(stored_view: Tuple, new_view: Optional[Tuple]) -> str:
    """对比落盘结论与当前规则层重放结论，归入一个分类桶。

    `new_view` 为 None 表示当前规则层**不再给出确定性结论**（改判为需裁判层）。
    """
    stored_layer = stored_view[0]
    if new_view is None:
        # 当前 rule 不判定：历史本就出自 llm → 离线不可复判；历史出自 rule → 确定性放松。
        return CATEGORY_LLM_DEPENDENT if stored_layer == "llm" else CATEGORY_UNDETERMINIZED

    if tuple(stored_view) == tuple(new_view):
        return CATEGORY_SAME

    old_gate, new_gate = _gate(stored_view), _gate(new_view)
    if not old_gate and new_gate:
        return CATEGORY_LOOSENED
    if old_gate and not new_gate:
        return CATEGORY_TIGHTENED
    # 门禁结论没翻，只是过程字段变了：
    if stored_view[0] != new_view[0]:
        return CATEGORY_LAYER_CHANGE
    if stored_view[2] != new_view[2]:
        return CATEGORY_RISK_ONLY
    if stored_view[1] != new_view[1]:
        return CATEGORY_REASON_ONLY
    # passed 变了但 strict 未变（Standard 翻、Strict 稳）——仍按变向归类，不静默吞掉。
    return CATEGORY_LAYER_CHANGE


def replay_records(run_dirs: Sequence[str], cases: Dict[str, TestCase], judge) -> List[dict]:
    """逐 run 逐 attempt 重放规则层，产出对比记录（只读，不触碰任何文件写入）。"""
    records: List[dict] = []
    for run_dir in run_dirs:
        run_name = Path(run_dir).parent.name
        try:
            content = Path(run_dir).read_text(encoding="utf-8")
        except OSError as exc:
            records.append({"run": run_name, "case": "", "category": CATEGORY_NOT_RECOMPUTABLE, "why": f"read_failed:{exc}"})
            continue
        for line in content.splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                records.append({"run": run_name, "case": "", "category": CATEGORY_NOT_RECOMPUTABLE, "why": "malformed_line"})
                continue
            stored = rec.get("result") or {}
            trace_raw = rec.get("trace")
            case = cases.get(stored.get("case_id"))
            if case is None or trace_raw is None:
                records.append(
                    {
                        "run": run_name,
                        "case": stored.get("case_id", ""),
                        "category": CATEGORY_NOT_RECOMPUTABLE,
                        "why": "missing_case" if case is None else "missing_trace",
                    }
                )
                continue
            stored_view = view_from_stored(stored)
            try:
                new_view = view_from_eval(judge._rule_based(case, AgentTrace(**trace_raw)))
            except Exception as exc:  # noqa: BLE001 - 重放异常即不可复判，不吞成「同结论」
                records.append(
                    {
                        "run": run_name,
                        "case": case.id,
                        "category": CATEGORY_NOT_RECOMPUTABLE,
                        "why": f"replay_error:{exc!r}",
                    }
                )
                continue
            records.append(
                {
                    "run": run_name,
                    "case": case.id,
                    "category": classify_flip(stored_view, new_view),
                    "old": list(stored_view),
                    "new": list(new_view) if new_view is not None else None,
                }
            )
    return records


def _regression_id(date_tag: str, records: Sequence[dict]) -> str:
    """确定性编号：只对「非 same 且可复判」的翻转排序取摘要，同输入同 id，不依赖账本自增。"""
    signature = sorted(
        f"{r['run']}::{r['case']}::{r['category']}"
        for r in records
        if r["category"] not in (CATEGORY_SAME, CATEGORY_NOT_RECOMPUTABLE, CATEGORY_LLM_DEPENDENT)
    )
    digest = hashlib.sha256(json.dumps(signature, ensure_ascii=False).encode("utf-8")).hexdigest()[:8]
    return f"creg-{date_tag}-{digest}"


def build_regression(records: Sequence[dict], *, runs: Sequence[str], generated_at: str) -> dict:
    """把逐 attempt 记录汇成一份回归回放报告（含判据身份、翻转计数、低置信缺口）。"""
    by_category: Dict[str, int] = {cat: 0 for cat in CATEGORIES}
    for r in records:
        by_category[r["category"]] = by_category.get(r["category"], 0) + 1

    def ids_of(cat: str) -> List[str]:
        return sorted({f"{r['run']}::{r['case']}" for r in records if r["category"] == cat})

    date_tag = generated_at[:10].replace("-", "")
    loosened = ids_of(CATEGORY_LOOSENED)
    tightened = ids_of(CATEGORY_TIGHTENED)
    return {
        "regression_id": _regression_id(date_tag, records),
        "generated_at": generated_at,
        "runs_scanned": len(list(runs)),
        "records_total": len(records),
        "judge_fingerprint_after": criterion_code_fingerprint().get("combined"),
        "dataset_epoch": _current_epoch(),
        "by_category": by_category,
        "loosened": loosened,  # 变松方向清单：纪律 1 要求人工确认「没为过门禁放宽断言」
        "tightened": tightened,
        "not_recomputable": by_category[CATEGORY_NOT_RECOMPUTABLE],
        "llm_dependent": by_category[CATEGORY_LLM_DEPENDENT],
        "replayable": len(records) - by_category[CATEGORY_NOT_RECOMPUTABLE] - by_category[CATEGORY_LLM_DEPENDENT],
    }


def _current_epoch() -> str:
    try:
        return dataset_sha256(DEFAULT_DATASET)[:16]
    except Exception:  # noqa: BLE001 - 数据集不在（克隆态）只留空，不阻断报告
        return ""


def render_markdown(report: dict) -> str:
    lines = [
        "# 判据修订回归回放报告",
        "",
        f"- 编号（`regression_ref`）：`{report['regression_id']}`",
        f"- 生成时间：{report['generated_at']}",
        f"- 扫描 run：{report['runs_scanned']} 个 · 记录：{report['records_total']} 条 · 可复判：{report['replayable']} 条",
        f"- 判据代码指纹（after，P0-2）：`{report['judge_fingerprint_after'] or '未记录'}`",
        f"- 数据集代际：`{report['dataset_epoch'] or '未知'}`",
        f"- 诚实缺口：llm 层依赖不可复判 {report['llm_dependent']} 条 · 不可复判 {report['not_recomputable']} 条",
        "",
        "## 分类计数",
        "",
        "| 分类 | 条数 |",
        "|---|---|",
    ]
    for cat in CATEGORIES:
        lines.append(f"| {cat} | {report['by_category'].get(cat, 0)} |")
    lines.append("")
    lines += [
        f"> **变松（loosened）{len(report['loosened'])} 条**——纪律 1 要求逐条确认这是「修判据缺陷」而非「为过门禁放宽断言」。",
        "",
    ]
    if report["loosened"]:
        lines += ["## 变松清单（fail→pass，须人工确认）", ""]
        lines += [f"- `{item}`" for item in report["loosened"]]
        lines.append("")
    if report["tightened"]:
        lines += ["## 变严清单（pass→fail）", ""]
        lines += [f"- `{item}`" for item in report["tightened"]]
        lines.append("")
    lines.append(
        "> 报告即产物：`conclusion=win/regress/boundary` 与签字由人裁决（见 09 §3.4），本脚本不判定、不阻断。"
    )
    return "\n".join(lines) + "\n"


def _collect_run_dirs(run: Optional[str], pattern: str, root: Path) -> List[str]:
    if run:
        base = Path(run)
        if base.is_file():
            return [str(base)]
        candidate = base / "results.jsonl"
        if candidate.is_file():
            return [str(candidate)]
        return sorted(str(p) for p in base.glob("**/results.jsonl"))
    return sorted(str(p) for p in root.glob(pattern))


def main() -> int:
    parser = argparse.ArgumentParser(description="P1-4 判据修订回归回放（只读、零模型、不切代）")
    parser.add_argument("--run", default="", help="单个 run 目录或 results.jsonl（不给则按 --glob 扫）")
    parser.add_argument("--glob", default=DEFAULT_RUN_GLOB, help="默认扫 reports/runs/**/results.jsonl")
    parser.add_argument("--dataset", default=None, help="用例来源 jsonl（默认合并 cases/*.jsonl，同 _f1 取证口径）")
    parser.add_argument("--output", default="", help="写报告 JSON 到此路径（不给则只打印、不落盘）")
    parser.add_argument("--md-output", default="", help="写人读报告到此路径（不给则不落盘）")
    args = parser.parse_args()

    root = Path(__file__).resolve().parent.parent
    run_dirs = _collect_run_dirs(args.run or None, args.glob, root)
    if not run_dirs:
        print("[warn] 没有匹配到任何 results.jsonl（历史 run 可能未落盘或被清理）")
        return 0  # 报告即产物，无输入如实说「没扫到」，不判红

    cases = _load_cases_map(args.dataset, root)
    if not cases:
        print("[warn] 未加载到用例集，无法把 trace 关联回判据输入", file=sys.stderr)
        return 0

    from src.engine.judge import LayeredJudge  # 延迟导入：只在真要重放时用规则层

    records = replay_records(run_dirs, cases, LayeredJudge())
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    report = build_regression(records, runs=run_dirs, generated_at=generated_at)

    print(f"[info] regression {report['regression_id']} over {report['runs_scanned']} runs / {report['records_total']} records")
    print(
        "[result] "
        + " ".join(f"{cat}:{report['by_category'][cat]}" for cat in CATEGORIES if report["by_category"][cat])
    )
    print(
        f"[flip] loosened={len(report['loosened'])} tightened={len(report['tightened'])} "
        f"| replayable={report['replayable']} llm_dependent={report['llm_dependent']} not_recomputable={report['not_recomputable']}"
    )

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[report] {out_path}")
    if args.md_output:
        md_path = Path(args.md_output)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(render_markdown(report), encoding="utf-8")
        print(f"[report] {md_path}")

    return 0


def _load_cases_map(dataset: Optional[str], root: Path) -> Dict[str, TestCase]:
    cases: Dict[str, TestCase] = {}
    if dataset:
        loaded, _ = load_cases(dataset, dedupe=True)
        for case in loaded:
            cases[case.id] = case
        return cases
    for path in sorted((root / "cases").glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                case = TestCase(**json.loads(line))
                cases[case.id] = case
    return cases


if __name__ == "__main__":
    sys.exit(main())
