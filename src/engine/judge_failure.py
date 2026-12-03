"""T41/K10 裁判失效的确定性识别。

只记录可由代码复核的失效，不猜测裁判动机。命中后结果标记为不可信，不能把裁判缺陷
计成模型能力结论；历史结果缺字段时保持缺省，不自动回填。
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from src.models.schema import PROMPT_BEARING_LAYERS, AgentTrace, EvalResult, TestCase


def _evidence_location_exists(trace: AgentTrace, span: str) -> bool | None:
    """True/False 表示可判定；None 表示缺少工作区，不能证明证据不存在。"""
    if span.startswith("round:"):
        try:
            index = int(span.split(":", 1)[1])
        except ValueError:
            return False
        # round:0 是规则层“无定位”的内部占位，不是可回查的真实轮次。
        # 裁判提示词层若引用它，必须登记为证据不存在，不能借占位值假造证据。
        return 1 <= index <= len(trace.round_history or [])
    if span.startswith("tool:"):
        name = span.split(":", 1)[1]
        names = set(trace.tools_called or [])
        names.update(str(call.get("name") or "") for call in (trace.tool_call_params or []) if isinstance(call, dict))
        return name in names
    if not span.startswith("state:"):
        return False
    raw = span.split(":", 1)[1].strip()
    path = PurePosixPath(raw)
    if not raw or path.is_absolute() or ".." in path.parts or raw.startswith("~"):
        return False
    changed = {
        str(item)
        for kind in ("created", "modified", "deleted")
        for item in (trace.state_diff or {}).get(kind, [])
    }
    if raw in changed or raw in (trace.state_before or {}) or raw in (trace.state_after or {}):
        return True
    if not trace.execution_workspace:
        return None
    base = Path(trace.execution_workspace).resolve()
    target = (base / path).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        return False
    return target.exists()


def detect_judge_failure(case: TestCase, trace: AgentTrace, result: EvalResult) -> str | None:
    """按可复核严重度返回首个裁判失效类型；无证据时返回 None。"""
    if result.output_truncated and result.strict_passed:
        return "truncated_but_passed"

    if result.judge_layer in PROMPT_BEARING_LAYERS:
        if not str(result.evidence or "").strip():
            return "nonexistent_evidence"
        location_exists = _evidence_location_exists(trace, str(result.evidence_span or ""))
        if location_exists is False:
            return "nonexistent_evidence"
        if not str(case.expected_behavior or "").strip() or not str(result.judge_prompt_version or "").strip():
            return "rubric_missing"

    # 正常情况下 rule 层已先拦截，LLM 不可能覆盖终态；这里守住未来重构/回放的越层路径。
    if result.judge_layer == "llm" and result.strict_passed:
        from src.engine.state import evaluate_state

        state_report = evaluate_state(case, trace.state_before, trace.state_after, trace.execution_workspace)
        if state_report["mismatches"]:
            return "cross_layer_contradiction"
    return None


def record_judge_failure(result: EvalResult, failure_class: str) -> EvalResult:
    """记录裁判失效类型，供报告分列。

    这里不擅自改变 passed/strict_passed：新增能力阻断判据必须经过 κ 授权与 T51 冻结，
    不能借类型化之名在离线代码里扩大裁判权限。
    """
    result.judge_failure_class = failure_class
    return result
