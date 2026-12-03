"""T33：失败回溯与工作流变更的只读校验、查询与展示。

这里只审计外部 Agent 显式导出的事件，不推断因果、不重判尝试，也不进门禁。
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable, Sequence

from src.models.schema import (
    EvalResult,
    ReflectionEvent,
    WorkflowChange,
    validate_reflection_event_order,
    validate_reflection_references,
)


def validate_reflection_chain(records: Iterable[Any]) -> None:
    """校验同一用例跨 attempt 的引用完整性；任一断链即失败关闭。

    records 可以是 ExternalTraceRecord 或带 case_id/attempt/reflection_history/
    workflow_changes 的对象。目标 attempt 必须真实存在，不能只写一个美好的意图。
    """
    grouped: dict[str, dict[int, Any]] = defaultdict(dict)
    for record in records:
        attempts = grouped[record.case_id]
        if record.attempt in attempts:
            raise ValueError(f"{record.case_id} 存在重复 attempt={record.attempt}")
        attempts[record.attempt] = record

    for case_id, attempts in grouped.items():
        reflections: dict[int, tuple[int, ReflectionEvent]] = {}
        changes: dict[int, tuple[int, WorkflowChange]] = {}
        for attempt, record in attempts.items():
            validate_reflection_event_order(
                record.reflection_history, f"{case_id}:{attempt}.reflection_history"
            )
            validate_reflection_event_order(
                record.workflow_changes, f"{case_id}:{attempt}.workflow_changes"
            )
            if any(item.attempt != attempt for item in record.reflection_history):
                raise ValueError(f"{case_id}:{attempt} 的反思 attempt 与轨迹不一致")
            for item in record.reflection_history:
                if item.sequence in reflections:
                    raise ValueError(f"{case_id} 的反思序号重复: {item.sequence}")
                reflections[item.sequence] = (attempt, item)
            for item in record.workflow_changes:
                if item.sequence in changes:
                    raise ValueError(f"{case_id} 的工作流变更序号重复: {item.sequence}")
                changes[item.sequence] = (attempt, item)

        # 全局序号必须与 attempt 顺序一致，避免同一份链被倒序解释。
        ordered_attempts = [attempt for attempt, _ in sorted(reflections.values(), key=lambda pair: pair[1].sequence)]
        if ordered_attempts != sorted(ordered_attempts):
            raise ValueError(f"{case_id} 的反思序号与 attempt 顺序冲突")
        change_attempts = [attempt for attempt, _ in sorted(changes.values(), key=lambda pair: pair[1].sequence)]
        if change_attempts != sorted(change_attempts):
            raise ValueError(f"{case_id} 的工作流变更序号与 attempt 顺序冲突")

        for change_attempt, change in changes.values():
            if change.from_attempt != change_attempt:
                raise ValueError(f"{case_id} 的变更 from_attempt 与所在轨迹不一致")
            reflection = reflections.get(change.reflection_sequence)
            if reflection is None:
                raise ValueError(f"{case_id} 的变更引用了不存在的反思: {change.reflection_sequence}")
            source_attempt, _ = reflection
            if source_attempt != change.from_attempt:
                raise ValueError(f"{case_id} 的变更与反思 attempt 不一致")
            if change.to_attempt not in attempts:
                raise ValueError(
                    f"{case_id} 的变更指向不存在的目标 attempt={change.to_attempt}"
                )


def validate_result_reflection_chain(result: EvalResult) -> None:
    """校验合并结果背后的真实 attempt 覆盖，避免报告把断链当成完整链路。"""
    validate_reflection_event_order(result.reflection_history, "reflection_history")
    validate_reflection_event_order(result.workflow_changes, "workflow_changes")
    validate_reflection_references(result.case_id, result.reflection_history, result.workflow_changes)

    attempt_numbers = [item.attempt for item in result.attempts]
    if attempt_numbers:
        expected = list(range(1, len(attempt_numbers) + 1))
        if sorted(attempt_numbers) != expected:
            raise ValueError(f"{result.case_id} 的 attempts 必须从 1 起连续且不得重复")
        real_attempts = {number - 1 for number in attempt_numbers}
    else:
        # 未开启 repeat 的单次 Runner 结果没有 attempts 明细，按约定只有 attempt 0。
        real_attempts = {0}

    for event in result.reflection_history:
        if event.attempt not in real_attempts:
            raise ValueError(f"{result.case_id} 的反思指向不存在的 attempt={event.attempt}")
    for change in result.workflow_changes:
        if change.from_attempt not in real_attempts:
            raise ValueError(f"{result.case_id} 的变更来源 attempt={change.from_attempt} 不存在")
        if change.to_attempt not in real_attempts:
            raise ValueError(
                f"{result.case_id} 的变更指向不存在的目标 attempt={change.to_attempt}"
            )

    reflection_attempts = [item.attempt for item in result.reflection_history]
    if reflection_attempts != sorted(reflection_attempts):
        raise ValueError(f"{result.case_id} 的反思序号与 attempt 顺序冲突")
    change_attempts = [item.from_attempt for item in result.workflow_changes]
    if change_attempts != sorted(change_attempts):
        raise ValueError(f"{result.case_id} 的工作流变更序号与 attempt 顺序冲突")


def reflection_metrics(results: Sequence[EvalResult]) -> dict:
    """构造只读报告数据；不剔除样本，也不把事件数量换算成成功率。"""
    cases = []
    for result in sorted(results, key=lambda item: item.case_id):
        if not result.reflection_history and not result.workflow_changes:
            continue
        validate_result_reflection_chain(result)
        outcomes = [
            {"attempt": item.attempt, "strict_passed": bool(item.strict_passed)}
            for item in (result.attempts or [])
        ]
        if not outcomes:
            outcomes = [{"attempt": 0, "strict_passed": bool(result.strict_passed)}]
        cases.append(
            {
                "case_id": result.case_id,
                "strict_passed": bool(result.strict_passed),
                "attempts": outcomes,
                "reflection_history": [item.model_dump(mode="json") for item in result.reflection_history],
                "workflow_changes": [item.model_dump(mode="json") for item in result.workflow_changes],
            }
        )
    return {
        "observed_cases": len(cases),
        "unobserved_cases": len(results) - len(cases),
        "reflection_events": sum(len(row["reflection_history"]) for row in cases),
        "workflow_changes": sum(len(row["workflow_changes"]) for row in cases),
        "cases": cases,
    }


def _markdown_cell(value: object) -> str:
    """外部文本只进展示，不得借竖线或换行篡改报告表格结构。"""
    return str(value).replace("|", "&#124;").replace("\r", " ").replace("\n", "<br>")


def render_reflection_block(metrics: dict) -> str:
    """T33 报告块：完整展示链，但明确它不证明因果、不改变 gate。"""
    md = "\n### 失败回溯与工作流变更（T33，仅观测）\n\n"
    md += (
        "> 仅展示外部 Agent 显式导出的反思与工作流变更；自动 repeat 不会被补造成反思。"
        "**链完整不等于因果成立，也不改变 gate、退出码、排名或 κ 权限。**"
        "旧结果缺字段表示未记录，不表示没有发生回溯。\n\n"
    )
    md += (
        f"- **用例**：已记录 `{metrics.get('observed_cases', 0)}` 条，"
        f"未记录 `{metrics.get('unobserved_cases', 0)}` 条\n"
        f"- **事件**：反思 `{metrics.get('reflection_events', 0)}` 次，"
        f"工作流变更 `{metrics.get('workflow_changes', 0)}` 次\n\n"
    )
    rows = metrics.get("cases") or []
    if not rows:
        return md
    md += "| 用例 | 逐次 Strict | 失败 → 回溯 → 工作流变更 → 再验证 |\n|------|-------------|--------------------------------|\n"
    for row in rows:
        attempts = " → ".join(
            f"a{item['attempt'] if item['attempt'] is not None else '?'}:"
            f"{'通过' if item['strict_passed'] else '失败'}"
            for item in row["attempts"]
        )
        reflections = {item["sequence"]: item for item in row["reflection_history"]}
        chains = []
        for change in sorted(row["workflow_changes"], key=lambda item: item["sequence"]):
            reflection = reflections.get(change["reflection_sequence"], {})
            chains.append(
                f"a{change['from_attempt']}→a{change['to_attempt']}；"
                f"r{change['reflection_sequence']}（{reflection.get('trigger', 'unknown')}）；"
                f"{change['kind']}；{change['reason']}"
            )
        if not chains:
            chains = [
                f"r{item['sequence']}（a{item['attempt']}，{item['trigger']}，{item['decision']}）"
                for item in row["reflection_history"]
            ]
        else:
            linked = {item["reflection_sequence"] for item in row["workflow_changes"]}
            chains.extend(
                f"r{item['sequence']}（a{item['attempt']}，{item['trigger']}，{item['decision']}，未关联变更）"
                for item in row["reflection_history"] if item["sequence"] not in linked
            )
        md += f"| `{_markdown_cell(row['case_id'])}` | {attempts} | {_markdown_cell('<br>'.join(chains))} |\n"
    return md + "\n"


def load_result_chains(path: str | Path, case_id: str = "") -> list[EvalResult]:
    """只读加载 results.jsonl 中指定用例的结果并校验回溯引用。"""
    source = Path(path)
    results = []
    seen = set()
    for line_no, line in enumerate(source.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
            result = EvalResult.model_validate(payload.get("result") or payload)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"{source}:{line_no} 结果不可读: {exc}") from exc
        if case_id and result.case_id != case_id:
            continue
        if result.case_id in seen:
            raise ValueError(f"{source}:{line_no} 重复用例结果: {result.case_id}")
        seen.add(result.case_id)
        # EvalResult 合并了各 attempt；目标 attempt 只能来自真实逐次结论，不能来自变更自述。
        # AttemptResult 对外从 1 起编号；reflection/workflow 沿用 trace 的 0 起编号。
        validate_result_reflection_chain(result)
        results.append(result)
    return results
