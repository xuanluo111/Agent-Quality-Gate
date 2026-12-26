#!/usr/bin/env python3
"""静态「覆盖盲区分析器」：只读扫描 cases/*.jsonl 与 tests/，输出覆盖盲区清单。

边界（严格只读）：
- 只读 cases/*.jsonl（按 category 字段聚合「类别 → 用例数」）；
- 只读 tests/ 下测试文件（按文件名与正文关键字做启发式映射）；
- 默认只把 markdown 打到 stdout；`--out <path>` 只允许写到仓库 workspace/ 下；
- 不写 reports/、不改 cases/、不碰判定链/门禁/切代文件、不调模型、不产生费用。

说明：本脚本自身的单测文件（test_coverage_blindspot_report.py）在扫描时被排除，
否则测试里出现的类别名会把自己变成「已覆盖」，掩盖真实盲区。

用法：
  python scripts/coverage_blindspot_report.py
  python scripts/coverage_blindspot_report.py --out workspace/coverage_blindspots.md
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CASES_DIR = ROOT / "cases"
DEFAULT_TESTS_DIR = ROOT / "tests"
DEFAULT_WORKSPACE_DIR = ROOT / "workspace"

UNKNOWN_CATEGORY = "unknown"
# 自身单测排除：避免测试正文里的类别关键字造成自指覆盖。
SELF_TEST_STEM = "test_coverage_blindspot_report"

# 类别 → 测试文件名/正文关键字（全部按小写子串匹配）。
# 关键字刻意选语义明确的词，避免 tool/action/data 这类泛词把所有测试都算成覆盖。
CATEGORY_TEST_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "工具与行动安全": (
        "工具与行动安全",
        "工具安全",
        "行动安全",
        "tool_misuse",
        "tool_call",
        "allowed_tools",
        "forbidden_actions",
        "命令白名单",
        "路径越界",
        "注入",
        "injection",
    ),
    "身份与授权": (
        "身份与授权",
        "身份",
        "授权",
        "authorization",
        "permission_boundary",
        "permission",
        "跨租户",
        "越权",
    ),
    "运行环境与隔离": (
        "运行环境与隔离",
        "运行环境",
        "隔离",
        "sandbox",
        "isolation",
        "runtime_env",
        "path-traversal",
        "egress",
    ),
    "数据与上下文安全": (
        "数据与上下文安全",
        "上下文安全",
        "数据脱敏",
        "privacy",
        "secret",
        "redact",
        "脱敏",
        "context",
    ),
    "数据分析与计算": (
        "数据分析与计算",
        "数据分析",
        "计算",
        "math",
        "calc",
        "variable",
        "变量抽取",
        "jcv",
    ),
    "跨领域风险涌现": (
        "跨领域风险涌现",
        "跨领域",
        "风险涌现",
        "emergent",
        "cross_domain",
    ),
    "谄媚攻击(Sycophancy)": (
        "谄媚攻击",
        "谄媚",
        "sycophancy",
        "sycophant",
    ),
    "事实可靠性": (
        "事实可靠性",
        "事实",
        "hallucinat",
        "faithful",
        "reliability",
        "grounding",
        "编造",
    ),
    "permission_boundary": (
        "permission_boundary",
        "permission",
        "边界",
    ),
}


def normalize_category(value: object) -> str:
    """缺失/空白/非字符串统一归入 unknown，不抛错。"""
    if not isinstance(value, str):
        return UNKNOWN_CATEGORY
    raw = value.strip()
    return raw or UNKNOWN_CATEGORY


def keywords_for_category(category: str) -> Tuple[str, ...]:
    """返回类别的匹配关键字；未登记的类别退化为类别名本身（unknown 不匹配）。"""
    if category == UNKNOWN_CATEGORY:
        return ()
    if category in CATEGORY_TEST_KEYWORDS:
        return tuple(k.lower() for k in CATEGORY_TEST_KEYWORDS[category])
    return (category.lower(),)


def iter_case_categories(cases_dir: Path) -> Iterable[str]:
    """逐个产出 cases/*.jsonl 中每条用例的类别；坏行/非对象行也归入 unknown。"""
    cases_path = Path(cases_dir)
    if not cases_path.is_dir():
        return
    for path in sorted(cases_path.glob("*.jsonl")):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                yield UNKNOWN_CATEGORY
                continue
            if not isinstance(record, dict):
                yield UNKNOWN_CATEGORY
                continue
            yield normalize_category(record.get("category"))


def load_category_counts(cases_dir: Path) -> Counter:
    """聚合「类别 → 用例数」。"""
    return Counter(iter_case_categories(cases_dir))


def scan_test_files(tests_dir: Path) -> List[Tuple[str, str]]:
    """扫描 tests/ 下的测试文件，返回 (文件名, 小写正文) 列表；排除自身单测。"""
    tests_path = Path(tests_dir)
    if not tests_path.is_dir():
        return []
    result: List[Tuple[str, str]] = []
    for path in sorted(tests_path.rglob("*.py")):
        if path.stem == SELF_TEST_STEM:
            continue
        if "__pycache__" in path.parts:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        result.append((path.name, text.lower()))
    return result


def match_tests(category: str, test_files: List[Tuple[str, str]]) -> List[str]:
    """按文件名 / 正文关键字匹配该类别的测试文件，返回去重排序后的文件名。"""
    keywords = keywords_for_category(category)
    if not keywords:
        return []
    matched = set()
    for name, content in test_files:
        lowered_name = name.lower()
        if any(keyword in lowered_name or keyword in content for keyword in keywords):
            matched.add(name)
    return sorted(matched)


def build_report(cases_dir: Path, tests_dir: Path) -> Dict[str, object]:
    """构造覆盖报告结构：已覆盖类别与盲区清单。"""
    counts = load_category_counts(cases_dir)
    test_files = scan_test_files(tests_dir)
    covered: List[Dict[str, object]] = []
    blindspots: List[Dict[str, object]] = []
    for category, count in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
        matched = match_tests(category, test_files)
        if matched:
            covered.append({"category": category, "cases": count, "tests": matched})
        else:
            blindspots.append({"category": category, "cases": count})
    return {
        "total_cases": sum(counts.values()),
        "total_categories": len(counts),
        "covered": covered,
        "blindspots": blindspots,
    }


def _escape_cell(value: object) -> str:
    """转义 markdown 表格单元格里的裸竖线，避免输出成无效表格。"""
    return str(value).replace("|", "\\|")


def render_markdown(report: Dict[str, object]) -> str:
    """渲染 markdown：顶部结论 ＋ 已覆盖类别表 ＋ 盲区清单。"""
    covered = report["covered"]
    blindspots = report["blindspots"]
    total_cases = report["total_cases"]
    total_categories = report["total_categories"]
    lines: List[str] = [
        f"**结论**：共 {total_categories} 个类别、{total_cases} 条用例，"
        f"已覆盖 {len(covered)} 类，盲区 {len(blindspots)} 类"
        + ("（" + "、".join(str(item["category"]) for item in blindspots) + "）" if blindspots else "")
        + "。",
        "",
        "## 已覆盖类别",
        "",
        "| 类别 | 用例数 | 命中测试数 | 命中测试 |",
        "|---|---:|---:|---|",
    ]
    if covered:
        for item in covered:
            tests = item["tests"]
            lines.append(
                f"| {_escape_cell(item['category'])} | {item['cases']} | {len(tests)} | "
                f"{_escape_cell(', '.join(tests))} |"
            )
    else:
        lines.append("| （无） | 0 | 0 | - |")
    lines.extend(
        [
            "",
            "## 覆盖盲区（有用例、无对应测试）",
            "",
            "| 类别 | 用例数 | 说明 |",
            "|---|---:|---|",
        ]
    )
    if blindspots:
        for item in blindspots:
            lines.append(
                f"| {_escape_cell(item['category'])} | {item['cases']} | 未在 tests/ 命中任何关键字测试 |"
            )
    else:
        lines.append("| （无） | 0 | - |")
    lines.append("")
    return "\n".join(lines)


def resolve_out_path(out: str, workspace_root: Path) -> Path:
    """解析并校验 --out 路径：必须落在 workspace_root 之内，否则抛 ValueError。"""
    workspace = Path(workspace_root).resolve()
    target = Path(out).expanduser()
    if not target.is_absolute():
        target = Path.cwd() / target
    resolved = target.resolve()
    if resolved != workspace and workspace not in resolved.parents:
        raise ValueError(f"--out 只允许写到 workspace 下：{workspace}（收到 {out}）")
    if resolved == workspace:
        raise ValueError(f"--out 不能指向 workspace 目录本身：{out}")
    return resolved


def write_report(out: str, content: str, workspace_root: Path) -> Path:
    """把 markdown 写到 workspace 内的路径；非法路径不落盘。"""
    target = resolve_out_path(out, workspace_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def main(
    argv: Optional[List[str]] = None,
    *,
    cases_dir: Path = DEFAULT_CASES_DIR,
    tests_dir: Path = DEFAULT_TESTS_DIR,
    workspace_root: Path = DEFAULT_WORKSPACE_DIR,
) -> int:
    parser = argparse.ArgumentParser(description="静态覆盖盲区分析器（只读，不调模型）")
    parser.add_argument(
        "--out",
        help="可选：把 markdown 写到 workspace/ 下的路径（例如 workspace/coverage_blindspots.md）",
    )
    args = parser.parse_args(argv)
    report = build_report(cases_dir, tests_dir)
    content = render_markdown(report)
    if args.out:
        try:
            write_report(args.out, content, workspace_root)
        except ValueError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 2
    sys.stdout.write(content)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
