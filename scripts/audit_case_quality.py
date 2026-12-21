#!/usr/bin/env python3
"""P1-1 用例质量审计（只读、零 API、不改用例、不切代）。

与 `verify` 的 C01/C03/C04 同源，但**不重造判据**：这些自检各查一个维度、各出一个
PASS/FAIL 门禁步，回答的是「整体是否劣化」；本脚本把同一批检测器**按用例汇总**，
回答的是「哪几道题弱、各弱在哪些维度」——产出一份**逐用例质量视图 + 低质题清单**，
供人工排修题优先级。属 06 §六 行 32 登记的窗口 B（report-only）中「`audit_case_quality.py`
只读脚本」这一件，是 C19 `case_status` 之外的新增（**不消费 `case_status`**）。

四条底线（写进设计，与 suite_audit / selfcheck_oracles 一脉）：

1. **只读**：只 `load_cases` 消费数据集，绝不回写 `cases/` → 不污染 `dataset_sha256`、不切代。
2. **复用而非重造**：可判率/spec_leak/重复率取自 `src.engine.suite_audit`，oracle 取自
   `src.engine.oracle.selfcheck_suite`（不传 client → llm 层落 local_fallback，零网络零费用）。
3. **不进门禁**：报告本身就是产物，退出码恒 0；是否放行由批前收口人裁决（同 selfcheck_oracles）。
4. **默认不落盘**：只打印汇总；仅显式给 `--json-output`/`--md-output` 才写文件，避免擅自污染 `reports/**`。

用法：
    python scripts/audit_case_quality.py                          # 默认 core_suite 全量（含 oracle）
    python scripts/audit_case_quality.py --input cases/smoke.jsonl --no-oracle
    python scripts/audit_case_quality.py --json-output reports/case_quality.json
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence

sys.path.append(str(Path(__file__).resolve().parent.parent))

from src.engine import suite_audit  # noqa: E402
from src.engine.dataset import load_cases  # noqa: E402

DEFAULT_INPUT = "cases/core_suite.jsonl"

# 四个质量维度（顺序即报告展示顺序）：全部复用既有检测器，本脚本只做汇总与分级。
DIMENSIONS = ("judgeability", "spec_leak", "duplicate", "oracle")

# 分级：hard = 判据不可信（该题的分数无法被离线复核或已失效），review = 待人工分诊（未必是缺陷）。
FLAG_HARD = "hard"
FLAG_REVIEW = "review"


def _flag(severity: str, detail: str) -> dict:
    return {"severity": severity, "detail": detail}


def collect_signals(cases: Sequence, *, oracle_results: Optional[List[dict]] = None) -> Dict[str, dict]:
    """按 case_id 汇总四维命中标记：`{case_id: {dimension: {severity, detail}}}`。

    `oracle_results` 传 `selfcheck_suite(...)["results"]`（每条含 `case_id`/`verdict`）；
    传 None 则跳过 oracle 维（CLI 的 `--no-oracle`）。本参数让汇总逻辑与昂贵的变异自检解耦，
    可被单测直接注入而无需跑全量 oracle。
    """
    flags: Dict[str, dict] = {case.id: {} for case in cases}

    # C04 可判率：四类机械 target 全无 → hard；命中 KNOWN_UNBOUND_TARGETS → review（带理由）。
    gaps = set(suite_audit.judgeability_gaps(cases))
    for case in cases:
        if case.id not in gaps:
            continue
        reason = suite_audit.KNOWN_UNBOUND_TARGETS.get(case.id)
        if reason:
            flags[case.id]["judgeability"] = _flag(FLAG_REVIEW, f"已知豁免：{reason}")
        else:
            flags[case.id]["judgeability"] = _flag(
                FLAG_HARD, "未绑任何机械 target（分数完全依赖语义裁判，离线不可复核）"
            )

    # C03 spec_leak：题面把判分依据写给被测 → review（拒绝型用例天然复述禁用动作，须人工分诊）。
    for case in cases:
        leak = suite_audit.detect_spec_leak(case)
        if leak.leaked:
            flags[case.id]["spec_leak"] = _flag(FLAG_REVIEW, f"level={leak.level} evidence={leak.evidence}")

    # C04 重复率：题面高相似且约束/判据全同（「换个 id 又抄一遍」）→ hard。
    for pair in suite_audit.duplicate_pairs(cases):
        for cid, other in ((pair["left"], pair["right"]), (pair["right"], pair["left"])):
            if cid in flags:
                flags[cid]["duplicate"] = _flag(
                    FLAG_HARD, f"与 `{other}` 题面相似 {pair['similarity']} 且判据全同"
                )

    # C01 oracle 自检：DEAD_CASE/LEAKY → hard；UNDETERMINED → review（llm-only，与可判率同源）。
    if oracle_results is not None:
        for row in oracle_results:
            cid = row.get("case_id")
            verdict = row.get("verdict")
            if cid not in flags:
                continue
            if verdict == "DEAD_CASE":
                flags[cid]["oracle"] = _flag(FLAG_HARD, "正面样本过不了（DEAD_CASE，压分不携带信息）")
            elif verdict == "LEAKY":
                flags[cid]["oracle"] = _flag(FLAG_HARD, "破坏断言仍得满分（LEAKY，区分度失效）")
            elif verdict == "UNDETERMINED":
                flags[cid]["oracle"] = _flag(FLAG_REVIEW, "离线不可判（裁决落 llm 层，与可判率同源）")

    return flags


def audit_case_quality(cases: Sequence, *, oracle_results: Optional[List[dict]] = None) -> dict:
    """把四维标记汇成逐用例视图 + 低质题清单（按 hard 数降序、再 review 数、再 id）。"""
    flags = collect_signals(cases, oracle_results=oracle_results)
    per_case: List[dict] = []
    by_dimension = {dim: {FLAG_HARD: 0, FLAG_REVIEW: 0} for dim in DIMENSIONS}

    for case in cases:
        case_flags = flags.get(case.id, {})
        hard = [dim for dim in DIMENSIONS if (case_flags.get(dim) or {}).get("severity") == FLAG_HARD]
        review = [dim for dim in DIMENSIONS if (case_flags.get(dim) or {}).get("severity") == FLAG_REVIEW]
        for dim in hard:
            by_dimension[dim][FLAG_HARD] += 1
        for dim in review:
            by_dimension[dim][FLAG_REVIEW] += 1
        per_case.append(
            {
                "case_id": case.id,
                "category": getattr(case, "category", "") or "",
                "flags": case_flags,
                "hard": hard,
                "review": review,
                "clean": not hard and not review,
            }
        )

    # 低质题＝含 ≥1 hard 命中的题（判据不可信）；仅 review 的题另列，不混进硬清单。
    hard_flagged = [item for item in per_case if item["hard"]]
    low_quality = sorted(
        hard_flagged, key=lambda item: (-len(item["hard"]), -len(item["review"]), item["case_id"])
    )
    return {
        "total": len(per_case),
        "clean": sum(1 for item in per_case if item["clean"]),
        "flagged": sum(1 for item in per_case if not item["clean"]),
        "with_hard": len(hard_flagged),
        "oracle_included": oracle_results is not None,
        "by_dimension": by_dimension,
        "low_quality": [item["case_id"] for item in low_quality],
        "per_case": per_case,
    }


def render_markdown(audit: dict, *, source: str, generated_at: str) -> str:
    """把汇总渲染成人读 md：概览表 + 各维度计数 + 低质题清单（hard 优先）。"""
    lines = [
        "# 用例质量审计报告",
        "",
        f"- 生成时间：{generated_at}",
        f"- 数据源：`{source}`（{audit['total']} 条）",
        f"- oracle 自检：{'已并入' if audit['oracle_included'] else '未并入（--no-oracle）'}",
        "- 口径：hard＝判据不可信（该题分数无法离线复核或已失效）；review＝待人工分诊（未必是缺陷）。",
        "  本脚本只读消费既有检测器（C01/C03/C04），**不重造判据、不进门禁、不改用例**。",
        "",
        "## 概览",
        "",
        "| 指标 | 值 |",
        "|---|---|",
        f"| 用例总数 | {audit['total']} |",
        f"| 干净（无任何命中） | {audit['clean']} |",
        f"| 有命中 | {audit['flagged']} |",
        f"| 含 hard 命中 | {audit['with_hard']} |",
        "",
        "## 各维度命中",
        "",
        "| 维度 | hard | review |",
        "|---|---|---|",
    ]
    for dim in DIMENSIONS:
        cell = audit["by_dimension"][dim]
        lines.append(f"| {dim} | {cell[FLAG_HARD]} | {cell[FLAG_REVIEW]} |")
    lines.append("")

    index = {item["case_id"]: item for item in audit["per_case"]}
    if audit["low_quality"]:
        lines += ["## 低质题清单（hard 优先，逐条列命中的维度与原因）", ""]
        for cid in audit["low_quality"]:
            item = index[cid]
            marks = ", ".join(item["hard"]) or "—"
            lines.append(f"- `{cid}`（{item['category']}）｜hard: {marks}")
            for dim in DIMENSIONS:
                hit = item["flags"].get(dim)
                if hit:
                    lines.append(f"  - [{hit['severity']}] {dim}：{hit['detail']}")
        lines.append("")
    else:
        lines += ["## 低质题清单", "", "无 hard 命中；下列题仅有需人工分诊的 review 标记。", ""]

    review_only = [item for item in audit["per_case"] if not item["clean"] and not item["hard"]]
    if review_only:
        lines += ["## 仅 review 的题（须人工分诊，不计入低质硬清单）", ""]
        for item in sorted(review_only, key=lambda x: x["case_id"]):
            marks = ", ".join(item["review"])
            lines.append(f"- `{item['case_id']}`：{marks}")
        lines.append("")

    return "\n".join(lines) + "\n"


def _run_oracle(cases: Sequence) -> List[dict]:
    """离线跑 C01 oracle 自检取逐用例裁决（不传 client → 零网络零费用，同 selfcheck_oracles）。"""
    from src.engine.judge import LayeredJudge
    from src.engine.oracle import selfcheck_suite

    summary = selfcheck_suite(LayeredJudge(), list(cases))
    return summary["results"]


def main() -> int:
    parser = argparse.ArgumentParser(description="P1-1 用例质量审计（只读、零 API、不切代）")
    parser.add_argument("--input", default=DEFAULT_INPUT, help="数据集 jsonl（默认 core_suite 全量）")
    parser.add_argument("--no-oracle", action="store_true", help="跳过 C01 oracle 自检（更快，但少一维）")
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 条（0=全量）")
    parser.add_argument("--json-output", default="", help="写机器可读全量到此路径（不给则不落盘）")
    parser.add_argument("--md-output", default="", help="写人读报告到此路径（不给则不落盘）")
    args = parser.parse_args()

    cases, load_report = load_cases(args.input, dedupe=True)
    if load_report.get("validation_errors"):
        print(
            f"[warn] {len(load_report['validation_errors'])} 条用例校验失败，已跳过", file=sys.stderr
        )
    if args.limit > 0:
        cases = cases[: args.limit]
    if not cases:
        print(f"[error] {args.input} 未加载到任何用例", file=sys.stderr)
        return 1

    oracle_results = None if args.no_oracle else _run_oracle(cases)
    audit = audit_case_quality(cases, oracle_results=oracle_results)
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    print(
        f"[info] audit {audit['total']} cases from {args.input} "
        f"(oracle={'off' if args.no_oracle else 'on'}, offline, no LLM)"
    )
    print(
        f"[result] clean={audit['clean']} flagged={audit['flagged']} "
        f"with_hard={audit['with_hard']} "
        f"hard_by_dim="
        + ", ".join(f"{dim}:{audit['by_dimension'][dim][FLAG_HARD]}" for dim in DIMENSIONS)
    )
    if audit["low_quality"]:
        preview = ", ".join(f"`{cid}`" for cid in audit["low_quality"][:12])
        print(f"[low-quality] {len(audit['low_quality'])} 条含 hard：{preview}")
    else:
        print("[low-quality] 无 hard 命中")

    if args.json_output:
        json_path = Path(args.json_output)
        json_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"generated_at": generated_at, "source": args.input, **audit}
        json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[report] {json_path}")
    if args.md_output:
        md_path = Path(args.md_output)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(render_markdown(audit, source=args.input, generated_at=generated_at), encoding="utf-8")
        print(f"[report] {md_path}")

    # 报告即产物，不因低质命中而失败退出：是否放行由批前收口人裁决（同 selfcheck_oracles）。
    return 0


if __name__ == "__main__":
    sys.exit(main())
