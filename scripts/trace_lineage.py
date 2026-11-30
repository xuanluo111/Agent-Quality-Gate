#!/usr/bin/env python3
"""T34 只读查询风险台账 lineage；绝不回写台账或报告。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.engine.ledger_lineage import build_ledger_lineage


def query_lineage(ledger: dict, case_id: str, scope: str = "") -> list[dict]:
    entries, _ = build_ledger_lineage(ledger.get("entries") or {})
    matches = []
    for key, entry in entries.items():
        if entry.get("case_id") != case_id:
            continue
        if scope and entry.get("model") != scope:
            continue
        matches.append({"key": key, **entry})
    return sorted(matches, key=lambda item: item["key"])


def render_markdown(case_id: str, matches: list[dict]) -> str:
    lines = [f"# T34 台账 lineage：{case_id}", ""]
    if not matches:
        lines.append("未找到匹配条目；旧条目缺失败签名时只保持未知，不补造传播关系。")
        return "\n".join(lines) + "\n"
    for match in matches:
        propagation = match.get("propagation") or {}
        derived = match.get("derived_from") or {}
        lines.extend(
            [
                f"## `{match['key']}`",
                "",
                f"- 状态：`{match.get('status', 'unknown')}`",
                f"- derived_from：`{derived.get('case_id', '—')}`（run `{derived.get('run_id', '—')}`）",
                f"- 传播深度：`{propagation.get('depth', 0)}`",
                f"- 检测延迟：`{propagation.get('detection_delay_ms')}` ms",
                f"- 传播跨度：`{propagation.get('propagation_span_ms')}` ms",
                "- 下游用例：" + (", ".join(f"`{item}`" for item in propagation.get("downstream_case_ids", [])) or "—"),
                "- 下游 run：" + (", ".join(f"`{item}`" for item in propagation.get("downstream_run_ids", [])) or "—"),
                "- 下游批次：" + (", ".join(f"`{item}`" for item in propagation.get("downstream_batch_ids", [])) or "—"),
                "",
            ]
        )
    lines.append("> 传播链仅表示同模型、同失败签名的观察顺序，不证明因果关系，也不改变门禁。")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读追踪风险台账的下游用例、run 与批次")
    parser.add_argument("--case-id", required=True)
    parser.add_argument("--scope", default="", help="模型名；不传时返回该用例的所有模型分区")
    parser.add_argument("--ledger", default="reports/risk_ledger.json")
    parser.add_argument("--format", choices=("json", "markdown"), default="markdown")
    args = parser.parse_args(argv)

    path = Path(args.ledger)
    if not path.is_file():
        print(f"台账不存在：{path}", file=sys.stderr)
        return 1
    try:
        ledger = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"台账不可读：{exc}", file=sys.stderr)
        return 1
    matches = query_lineage(ledger, args.case_id, args.scope)
    if args.format == "json":
        print(json.dumps({"case_id": args.case_id, "scope": args.scope, "matches": matches}, ensure_ascii=False, indent=2))
    else:
        print(render_markdown(args.case_id, matches), end="")
    return 0 if matches else 2


if __name__ == "__main__":
    raise SystemExit(main())
