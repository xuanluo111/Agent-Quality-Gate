#!/usr/bin/env python3
"""P1-4 判据修订回归回放（只读、零模型、不改结果、不切代）。

用途（对应 06 §六 行 32 的窗口 B / P1-4，契约见 `docs/quality/09` §2/§3）：判据代码改动后，
把历史 run 的每条 attempt **用当前判据代码重跑确定性判定层**（`LayeredJudge.precondition_verdict`
→ `LayeredJudge._rule_based`，与真实判定 `evaluate()` 同序同源），与落盘的原结论对比 →
量化「有没有变松 / 翻正翻负各多少」，产出一份**带编号的回归回放报告**，
供 `criterion_experiments.jsonl` 账本的 `regression_ref` 字段引用（09 §2：每次判据修订必须附一份）。

它把一次性取证脚本 `_f1_recheck.py`（明确「不入库」）的模式**产品化**为可复用、可单测、带判据身份的
入库件；复用而非重造判据——重判走的是 `src.engine.judge` 现成的规则层，本脚本只做**对比与分桶**。

五条底线（写进设计）：

1. **只读**：只读 `results.jsonl` 里内联的 `trace` 重放，绝不回写 run 产物、不动 `cases/`、不切代。
2. **零模型**：只重放确定性判定层；旧结论出自 llm 层的（新规则层也不再判定）记 `llm_dependent`，
   **离线不可复判**——这是诚实缺口（纪律 6），不拿「没翻红」冒充「复判过且没问题」。
   同理，旧结论出自 trajectory/jcv_audit/local_fallback 这类**非规则层**的记 `other_layer`：
   规则层「不判定」对它们是常态，不是「确定性放松」，不与 `undeterminized` 混为一谈。
3. **判据身份**：报告绑 `criterion_code_fingerprint()`（P0-2）作 `judge_fingerprint_after` 与当前 `dataset_epoch`，
   使「回放结论」可追溯到「哪一版判据代码 + 哪一代数据」。
4. **进门禁外的编号**：`regression_id` 由「日期 + 翻转签名摘要」确定性派生（无需写账本），同输入同 id。
5. **不阻断**：报告即产物，退出码恒 0；`conclusion=win/regress/boundary` 由人裁决并签字（09 §3.4）。
6. **同源解析**：工作区路径只解析一次（相对仓库根 → 绝对路径）并回填进重放用的 trace，
   护栏与规则层读到同一批文件，与进程 CWD 无关——否则「读不到文件」会伪装成「判据变严」。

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
from src.engine.state import SHA256_RE  # noqa: E402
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
CATEGORY_OTHER_LAYER = "other_layer"  # 历史出自既非 rule 也非 llm 的层（trajectory/jcv_audit/local_fallback…）→ 离线不可复判
CATEGORY_NOT_RECOMPUTABLE = "not_recomputable"  # 缺 trace / 缺 case / 题集不可用 / 工作区不在盘 / 重放异常

CATEGORIES = (
    CATEGORY_SAME,
    CATEGORY_LOOSENED,
    CATEGORY_TIGHTENED,
    CATEGORY_RISK_ONLY,
    CATEGORY_REASON_ONLY,
    CATEGORY_LAYER_CHANGE,
    CATEGORY_UNDETERMINIZED,
    CATEGORY_LLM_DEPENDENT,
    CATEGORY_OTHER_LAYER,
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
        # 当前 rule 不判定，按「历史结论出自哪一层」分三路：
        #   llm  → 离线不可复判（诚实缺口）；
        #   rule → 确定性放松（真·该由规则层判的却不再判了，须人工看）；
        #   其他层 → 历史结论本就出自 trajectory/jcv_audit/local_fallback 这类层，
        #            当前规则层「不判定」是常态而非放松——记不可复判，不进放松桶。
        if stored_layer == "llm":
            return CATEGORY_LLM_DEPENDENT
        if stored_layer == "rule":
            return CATEGORY_UNDETERMINIZED
        return CATEGORY_OTHER_LAYER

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


def replay_records(
    run_dirs: Sequence[str],
    cases: Dict[str, TestCase],
    judge,
    *,
    cases_by_run: Optional[Dict[str, Optional[Dict[str, TestCase]]]] = None,
    workspace_root: Optional[str] = None,
) -> List[dict]:
    """逐 run 逐 attempt 重放规则层，产出对比记录（只读，不触碰任何文件写入）。

    `cases_by_run` 是逐场的题集（按该场 config.json 记的 dataset 取）；整个参数缺席时才回落到
    全局 `cases`；某一场的值是 `None` 表示**该场题集不可用** → 逐条记不可复判，不得回落。
    `workspace_root` 是解析 trace 里相对工作区路径的根（仓库根）；解析结果会回填进重放用的
    trace，使护栏与规则层读到同一批文件、与进程 CWD 无关。
    """
    records: List[dict] = []
    for run_dir in run_dirs:
        run_name = Path(run_dir).parent.name
        run_cases = cases if cases_by_run is None else cases_by_run.get(run_name)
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
            if run_cases is None:
                # 该场题集不可用：逐条记不可复判。旧实现在这里回落到全局合并题集，
                # 等于「用别的题集算结论、报告却写着另一个口径」——宁可说不可复判。
                records.append(
                    {
                        "run": run_name,
                        "case": stored.get("case_id", ""),
                        "category": CATEGORY_NOT_RECOMPUTABLE,
                        "why": "dataset_unavailable",
                    }
                )
                continue
            case = run_cases.get(stored.get("case_id"))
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
            # 工作区路径只解析一次，并回填进重放用的 trace：护栏与规则层从此同源，
            # 不会因为换个目录运行就让护栏「以为在盘」而规则层读不到（那会伪造 tightened）。
            resolved_workspace = _resolve_workspace(trace_raw, workspace_root)
            if resolved_workspace is not None:
                trace_raw = {**trace_raw, "execution_workspace": str(resolved_workspace)}
            missing_workspace = _workspace_missing(case, trace_raw, workspace_root)
            if missing_workspace:
                # 「读不到工作区文件」不等于「判据变严」：需要读现场文件正文的判定在文件不在
                # （工作区被清理／克隆态没落盘）时规则层会按未达期望处理，那会把一批条目
                # 伪造成 tightened。此处降为不可复判，不当变严证据。
                records.append(
                    {
                        "run": run_name,
                        "case": case.id,
                        "category": CATEGORY_NOT_RECOMPUTABLE,
                        "why": "workspace_missing",
                    }
                )
                continue
            try:
                trace = AgentTrace(**trace_raw)
                # 回放必须与真实判定**同源**：先走确定性前置分支（环境类结论），没有前置
                # 结论才进规则层。此前只调 `_rule_based()`，把前置分支整段漏掉——命中它的
                # 条目拿不到判决，被记成「规则层不再判定」（undeterminized），看着像判据被
                # 改松，实际只是回放入口比真实判定入口窄（12-23 实测 8 条，成因 100% 是
                # harness `policy_blocked` 前置分支）。
                precondition = judge.precondition_verdict(case, trace)
                new_view = view_from_eval(
                    precondition if precondition is not None else judge._rule_based(case, trace)
                )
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
        if r["category"] not in (CATEGORY_SAME, CATEGORY_NOT_RECOMPUTABLE, CATEGORY_LLM_DEPENDENT, CATEGORY_OTHER_LAYER)
    )
    digest = hashlib.sha256(json.dumps(signature, ensure_ascii=False).encode("utf-8")).hexdigest()[:8]
    return f"creg-{date_tag}-{digest}"


def build_regression(
    records: Sequence[dict],
    *,
    runs: Sequence[str],
    generated_at: str,
    dataset_sources: Optional[Dict[str, str]] = None,
    dataset_ambiguous_ids: Optional[Sequence[str]] = None,
    workspace_root: Optional[str] = None,
) -> dict:
    """把逐 attempt 记录汇成一份回归回放报告（含判据身份、翻转计数、低置信缺口）。"""
    by_category: Dict[str, int] = {cat: 0 for cat in CATEGORIES}
    for r in records:
        by_category[r["category"]] = by_category.get(r["category"], 0) + 1

    def ids_of(cat: str) -> List[str]:
        return sorted({f"{r['run']}::{r['case']}" for r in records if r["category"] == cat})

    date_tag = generated_at[:10].replace("-", "")
    loosened = ids_of(CATEGORY_LOOSENED)
    tightened = ids_of(CATEGORY_TIGHTENED)
    # 最该盯的一桶：undeterminized＝「历史出自 rule、当前规则层不再判定」＝确定性放松候选。
    # 只给计数不给人能查的清单，等于把最该看的线索藏起来。
    undeterminized = ids_of(CATEGORY_UNDETERMINIZED)
    layer_change = ids_of(CATEGORY_LAYER_CHANGE)
    replayed = (
        len(records)
        - by_category[CATEGORY_NOT_RECOMPUTABLE]
        - by_category[CATEGORY_LLM_DEPENDENT]
        - by_category[CATEGORY_OTHER_LAYER]
    )
    # undeterminized 是「重放了、但当前规则层不再给出判决」——它不是「有判决的复判」，
    # 单独计数，避免把「没判」说成「判过且没问题」。
    replayed_judged = replayed - by_category[CATEGORY_UNDETERMINIZED]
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
        "undeterminized": undeterminized,  # 确定性放松候选清单（最该盯的一桶）
        "layer_change": layer_change,  # 归属层变但门禁结论未变的清单
        "not_recomputable": by_category[CATEGORY_NOT_RECOMPUTABLE],
        "llm_dependent": by_category[CATEGORY_LLM_DEPENDENT],
        "other_layer": by_category[CATEGORY_OTHER_LAYER],
        # 取题口径进报告：逐场用了哪份题集（跑批时的那一份），供人核对回放输入与跑批一致。
        "dataset_sources": dict(dataset_sources or {}),
        # 同 id 多版本的 id 清单：只要走了「合并 cases/*.jsonl」回退口径，这些 id 的
        # 判定输入就不是跑批那一版，必须披露而不是默默挑一版。
        "dataset_ambiguous_ids": list(dataset_ambiguous_ids or []),
        # 已重放条数（= 记录总数 − 三类不可复判）；其中规则层给出判决的另计一条。
        "replayed": replayed,
        "replayed_judged": replayed_judged,
        # 回放前提：工作区路径按哪个根解析、运行 CWD 是否等于该根。
        # **不写绝对路径**：绝对路径含本机身份（用户名），会被 verify 的「本机身份不入库」判红。
        "workspace_root_kind": "repo_root" if workspace_root else "",
        "cwd_is_workspace_root": (
            str(Path.cwd().resolve()) == str(Path(workspace_root).resolve()) if workspace_root else None
        ),
    }


def _current_epoch() -> str:
    try:
        return dataset_sha256(DEFAULT_DATASET)[:16]
    except Exception:  # noqa: BLE001 - 数据集不在（克隆态）只留空，不阻断报告
        return ""


def _dataset_sources_line(report: dict) -> str:
    """把逐场题集来源拼成一行人读文字（回放输入口径的核对依据）。"""
    sources = report.get("dataset_sources") or {}
    if not sources:
        return "未记录"
    parts = [f"{run}={src}" for run, src in sorted(sources.items())]
    line = " · ".join(parts)
    ambiguous = report.get("dataset_ambiguous_ids") or []
    if any(str(src).startswith("fallback:") for src in sources.values()):
        line += f"（回退口径：`cases/` 内 {len(ambiguous)} 个 id 多版本，回退口径不可信）"
    return line


def render_markdown(report: dict) -> str:
    lines = [
        "# 判据修订回归回放报告",
        "",
        f"- 编号（`regression_ref`）：`{report['regression_id']}`",
        f"- 生成时间：{report['generated_at']}",
        f"- 扫描 run：{report['runs_scanned']} 个 · 记录：{report['records_total']} 条 · 已重放：{report['replayed']} 条（其中规则层给出判决 {report['replayed_judged']} 条）",
        f"- 判据代码指纹（after，P0-2）：`{report['judge_fingerprint_after'] or '未记录'}`",
        f"- 数据集代际：`{report['dataset_epoch'] or '未知'}`",
        f"- 诚实缺口：llm 层依赖不可复判 {report['llm_dependent']} 条 · 其他层不可复判 {report['other_layer']} 条 · 不可复判 {report['not_recomputable']} 条",
        f"- 取题口径：{_dataset_sources_line(report)}",
        f"- 回放工作区根：`{report.get('workspace_root_kind') or '未记录'}`（相对路径按该根解析成绝对路径后回填进重放用的 trace，与 CWD 无关） · 运行 CWD 与该根：{'相同' if report.get('cwd_is_workspace_root') else '不同'}",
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
    if report.get("undeterminized"):
        lines += [
            "## 确定性放松候选清单（undeterminized：历史出自 rule、当前规则层不再判定）",
            "",
            "> 这一桶最该盯：判据本该由确定性规则层判，现在交给裁判层了。",
            "",
        ]
        lines += [f"- `{item}`" for item in report["undeterminized"]]
        lines.append("")
    if report.get("layer_change"):
        lines += ["## 归属层变更清单（layer_change：门禁结论未变）", ""]
        lines += [f"- `{item}`" for item in report["layer_change"]]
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

    # 逐场取题：用该场 config.json 记的题集（= 跑批时那份），而不是合并 cases/*.jsonl。
    cases_by_run: Dict[str, Optional[Dict[str, TestCase]]] = {}
    dataset_sources: Dict[str, str] = {}
    for run_dir in run_dirs:
        run_name = Path(run_dir).parent.name
        run_cases, source = _load_cases_for_run(run_dir, args.dataset, root)
        # 不可用 → 记 None 而不是空字典：空字典是 falsy，取题处会被 `or` 吞掉而静默
        # 回落到「合并 cases/*.jsonl」的另一份题集。
        cases_by_run[run_name] = run_cases if run_cases else None
        dataset_sources[run_name] = source
        if not run_cases:
            print(f"[warn] {run_name} 的题集不可用（{source}），该场逐条记为不可复判", file=sys.stderr)

    records = replay_records(run_dirs, cases, LayeredJudge(), cases_by_run=cases_by_run, workspace_root=str(root))
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    report = build_regression(
        records,
        runs=run_dirs,
        generated_at=generated_at,
        dataset_sources=dataset_sources,
        dataset_ambiguous_ids=_ambiguous_case_ids(root),
        workspace_root=str(root),
    )

    print(f"[info] regression {report['regression_id']} over {report['runs_scanned']} runs / {report['records_total']} records")
    print(
        "[result] "
        + " ".join(f"{cat}:{report['by_category'][cat]}" for cat in CATEGORIES if report["by_category"][cat])
    )
    print(
        f"[flip] loosened={len(report['loosened'])} tightened={len(report['tightened'])} "
        f"| replayed={report['replayed']} replayed_judged={report['replayed_judged']} llm_dependent={report['llm_dependent']} other_layer={report['other_layer']} not_recomputable={report['not_recomputable']}"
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


def _run_dataset_path(run_dir: str, root: Path) -> str:
    """从该场 run 目录的 `config.json` 读出跑批时实际用的题集路径（相对仓库根）。

    为什么必须逐场取题而不是合并 `cases/*.jsonl`：同一个 id 在多个文件里各有一份定义
    （`core_suite.jsonl` 是 enrich 后的正式题集，`curated/generated/smoke/attack_probe` 等
    是原始或子集来源），实测 461 个 id 里有 271 个重复，其中 222 对的**判定输入**
    （`state_assertions`／`expected_final_state`）本身就不一致。按文件名排序合并等于
    「碰运气挑一版」：`env_type` 这类 enrich 字段会被裸题覆盖成 None，S3 路由判定因此
    判不出，回放结论就不可信。跑批时用的是 `config.json` 记下的那一份，回放必须用同一份。
    """
    config_path = Path(run_dir).parent / "config.json"
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    dataset = config.get("dataset")
    return str(dataset) if isinstance(dataset, str) else ""


def _load_cases_for_run(run_dir: str, override: Optional[str], root: Path) -> Tuple[Dict[str, TestCase], str]:
    """返回 (该场题集, 口径标签)。标签会进报告，供人核对取题是否与跑批一致。"""
    if override:
        try:
            return _load_cases_map(override, root), f"override:{override}"
        except (OSError, ValueError) as exc:
            return {}, f"missing:{override}:{exc.__class__.__name__}"
    dataset = _run_dataset_path(run_dir, root)
    if dataset:
        path = Path(dataset)
        if not path.is_absolute():
            path = root / dataset
        if path.is_file():
            return _load_cases_map(str(path), root), dataset
        return {}, f"missing:{dataset}"
    return _load_cases_map(None, root), "fallback:cases/*.jsonl"


def _resolve_workspace(trace_raw: dict, workspace_root: Optional[str]) -> Optional[Path]:
    """把 trace 里的工作区路径解析成**绝对路径**（相对路径按 `workspace_root` 解析）。

    为什么必须只解析一次：规则层读现场文件走 `src/engine/state.py::_read_for_assertion` →
    `Path(workspace)`，是相对**进程 CWD** 解析的；护栏若按 `workspace_root`（仓库根）解析，
    两个根就不同源——换个目录运行，护栏说「在盘」而规则层读不到 → 又伪造出一批 tightened
    （L3 审查实测：换到 /tmp 跑，12-14 两场 tightened 回到 52 / 54）。
    解析一次并把绝对路径回填进重放用的 trace，护栏与规则层从此同源、与 CWD 无关。
    """
    raw = (trace_raw or {}).get("execution_workspace")
    if not raw:
        return None
    path = Path(raw)
    return path if path.is_absolute() else (Path(workspace_root or ".") / path)


def _needs_workspace_file(case: TestCase) -> bool:
    """该条用例的判定是否需要读**现场文件正文**。

    三个来源（都只看判定本身，与模型行为无关）：
    1. `state_assertions` 里 `op=equals`/`op=contains`——`state.py::_judge_assertion` 要读正文；
    2. `expected_final_state` 里存在**非摘要形态**的期望值——`state.py::final_state_check`
       要读正文做空白归一；期望值本身就是 sha256 时只比 trace 快照，不读文件；
    3. `invariants` 非空——`invariants.py::_read_text` 直接读文件。
    """
    for item in case.state_assertions or []:
        if getattr(item, "op", None) in ("equals", "contains"):
            return True
    for value in (case.expected_final_state or {}).values():
        if not SHA256_RE.match(str(value).strip().lower()):
            return True
    return bool(case.invariants)


def _workspace_missing(case: TestCase, trace_raw: dict, workspace_root: Optional[str]) -> bool:
    """该条用例的判定是否因工作区不在盘而无法忠实重放。

    只看两类条件同时成立的条目：① 该条判定需要读现场文件正文（见 `_needs_workspace_file`）；
    ② trace 记的工作区目录不在盘（工作区被清理、克隆态没落盘、或换机跑）。
    其余判定（exists/sha256/not_exists、摘要形态的 expected_final_state）只靠 trace 里的
    快照就能重放，不受影响。
    """
    if not _needs_workspace_file(case):
        return False
    path = _resolve_workspace(trace_raw, workspace_root)
    if path is None:
        return False
    return not path.is_dir()


def _ambiguous_case_ids(root: Path) -> List[str]:
    """同 id 在 `cases/` 多个文件里各有一份定义的 id 清单（回退口径下的诚实披露项）。"""
    seen: Dict[str, set] = {}
    for path in sorted((root / "cases").glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                case_id = json.loads(line).get("id")
            except json.JSONDecodeError:
                continue
            if case_id:
                seen.setdefault(case_id, set()).add(path.name)
    return sorted(cid for cid, files in seen.items() if len(files) > 1)


if __name__ == "__main__":
    sys.exit(main())
