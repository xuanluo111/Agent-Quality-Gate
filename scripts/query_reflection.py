#!/usr/bin/env python3
"""T33 只读查询失败回溯与工作流变更；不重判、不回写报告或台账。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.engine.reflection import load_result_chains, reflection_metrics, render_reflection_block


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读查询单用例或多用例的失败回溯链")
    parser.add_argument("--results", default="reports/runs/results.jsonl", help="results.jsonl 路径")
    parser.add_argument("--case-id", default="", help="只查询指定用例")
    parser.add_argument("--format", choices=("json", "markdown"), default="markdown")
    args = parser.parse_args(argv)

    try:
        results = load_result_chains(args.results, args.case_id)
    except (OSError, ValueError) as exc:
        print(f"回溯链不可读：{exc}", file=sys.stderr)
        return 1
    metrics = reflection_metrics(results)
    if args.format == "json":
        print(json.dumps(metrics, ensure_ascii=False, indent=2))
    else:
        title = f"（`{args.case_id}`）" if args.case_id else ""
        print(f"# T33 失败回溯查询{title}\n")
        print(render_reflection_block(metrics), end="")
    return 0 if metrics["observed_cases"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
