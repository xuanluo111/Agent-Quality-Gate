#!/usr/bin/env python3
"""判据类型分布：一条用例到底靠什么被裁决（只读、零依赖、不改数据集）。

C04 只回答「有没有绑机械 target」，这里补一个更有用的视图：

- 终态型：`state_assertions` 或 `expected_final_state` 非空，通过与否由工作区终态机器可判；
- 约束型：没有终态断言，只靠 `allowed_tools` / `forbidden_actions` 等约束，
  实际由规则层、轨迹层或 LLM 裁判裁决；
- 未绑：四类 target 全空（现存 2 条，走 C04 已知豁免）。

用法：
    python scripts/case_judge_profile.py          # 文本
    python scripts/case_judge_profile.py --json   # JSON
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INPUT = ROOT / "cases" / "core_suite.jsonl"
TERMINAL_FIELDS = ("state_assertions", "expected_final_state")
TARGET_FIELDS = TERMINAL_FIELDS + ("allowed_tools", "forbidden_actions")
FEATURE_FIELDS = ("expected_variables", "requires_human_confirm", "requires_abstraction", "invariants")


def load_rows(path: Path) -> List[dict]:
    rows: List[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def kind_of(row: dict) -> str:
    if any(row.get(field) for field in TERMINAL_FIELDS):
        return "terminal"
    if any(row.get(field) for field in TARGET_FIELDS):
        return "constraint"
    return "unbound"


def profile(rows: List[dict]) -> Dict[str, object]:
    kinds = Counter(kind_of(row) for row in rows)
    by_category: Dict[str, Dict[str, int]] = {}
    for row in rows:
        bucket = by_category.setdefault(
            str(row.get("category", "")),
            {"terminal": 0, "constraint": 0, "unbound": 0},
        )
        bucket[kind_of(row)] += 1
    features = {field: sum(1 for row in rows if row.get(field)) for field in FEATURE_FIELDS}
    total = len(rows)
    return {
        "total": total,
        "terminal": kinds.get("terminal", 0),
        "constraint": kinds.get("constraint", 0),
        "unbound": kinds.get("unbound", 0),
        "terminal_ratio": round(kinds.get("terminal", 0) / total, 4) if total else None,
        "features": features,
        "by_category": dict(sorted(by_category.items())),
    }


def render_text(report: Dict[str, object]) -> str:
    lines = [
        f"用例总数: {report['total']}",
        f"终态型（终态断言机器可判）: {report['terminal']}（占比 {report['terminal_ratio']}）",
        f"约束型（靠约束与裁判裁决）: {report['constraint']}",
        f"未绑机械 target: {report['unbound']}",
        "",
        "特性计数:",
    ]
    for field, count in report["features"].items():
        lines.append(f"  {field}: {count}")
    lines += ["", "按类别（终态型 / 约束型 / 未绑）:"]
    for category, bucket in report["by_category"].items():
        lines.append(
            f"  {category}: {bucket['terminal']} / {bucket['constraint']} / {bucket['unbound']}"
        )
    return "\n".join(lines) + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="判据类型分布（只读、零 API）")
    parser.add_argument("--input", default=str(DEFAULT_INPUT))
    parser.add_argument("--json", action="store_true", help="只输出 JSON")
    args = parser.parse_args(argv)
    report = profile(load_rows(Path(args.input)))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_text(report), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
