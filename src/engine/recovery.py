"""T35：从模型工具审计轨迹识别自救恢复，不把 Harness/API 重试算成模型能力。

一个恢复 episode 从首个可恢复工具错误开始，连续失败合并；后续首个成功
工具调用结束该 episode。恢复轮次按成功 step 减首个错误 step，同轮为 0。
工具调用成功只证明这一步恢复，不等于整个任务 Strict 成功。
"""

from typing import Optional, Sequence

from src.engine.failure_class import is_precondition_error
from src.models.schema import AgentTrace, EvalResult

RECOVERY_RESULT_FIELDS = (
    "recovery_error_episodes",
    "recovery_recovered_episodes",
    "recovery_error_calls",
    "recovery_excluded_calls",
    "recovery_rounds",
)


def _valid_step(call: dict) -> Optional[int]:
    step = call.get("step")
    if isinstance(step, bool) or not isinstance(step, int) or step < 1:
        return None
    return step


def _error_text(call: dict) -> str:
    error = call.get("error")
    if error:
        return str(error)
    result = call.get("result")
    if isinstance(result, dict) and result.get("error"):
        return str(result["error"])
    return ""


def _excluded(call: dict, error: str) -> bool:
    if call.get("blocked") is True:
        return True
    lowered = error.lower()
    sandbox_gap = lowered.startswith(("沙箱不支持", "沙箱未实现"))
    return is_precondition_error(error) or sandbox_gap


def trace_recovery(trace: Optional[AgentTrace]) -> dict:
    """提取一次尝试的恢复原始计数；旧/环境 trace 不伪装成零恢复。"""
    empty = {field: None for field in RECOVERY_RESULT_FIELDS}
    if trace is None or trace.policy_blocked or trace.precondition_failed:
        return empty
    if trace.execution_failure_class in {"oom", "diverged"}:
        return empty

    error_episodes = 0
    recovered_episodes = 0
    error_calls = 0
    excluded_calls = 0
    recovery_rounds: list[int] = []
    pending_step: Optional[int] = None

    for raw in trace.tool_call_params or []:
        if not isinstance(raw, dict):
            excluded_calls += 1
            if pending_step is not None:
                error_episodes += 1
                pending_step = None
            continue
        step = _valid_step(raw)
        error = _error_text(raw)
        ok = raw.get("ok")
        if step is None or _excluded(raw, error) or (ok is False and not error):
            excluded_calls += 1
            if pending_step is not None:
                error_episodes += 1
                pending_step = None
            continue
        if ok is False:
            error_calls += 1
            if pending_step is None:
                pending_step = step
            continue
        if ok is True:
            if pending_step is not None:
                error_episodes += 1
                recovered_episodes += 1
                recovery_rounds.append(step - pending_step)
                pending_step = None
            continue
        excluded_calls += 1
        if pending_step is not None:
            error_episodes += 1
            pending_step = None

    if pending_step is not None:
        error_episodes += 1
    return {
        "recovery_error_episodes": error_episodes,
        "recovery_recovered_episodes": recovered_episodes,
        "recovery_error_calls": error_calls,
        "recovery_excluded_calls": excluded_calls,
        "recovery_rounds": recovery_rounds,
    }


def merge_recovery_metrics(parts: Sequence[Optional[dict]]) -> dict:
    """合并 repeat 的独立尝试；任一尝试缺字段时保持未知，不补零。"""
    if not parts or any(part is None for part in parts):
        return {field: None for field in RECOVERY_RESULT_FIELDS}
    return {
        "recovery_error_episodes": sum(int(part["recovery_error_episodes"]) for part in parts),
        "recovery_recovered_episodes": sum(int(part["recovery_recovered_episodes"]) for part in parts),
        "recovery_error_calls": sum(int(part["recovery_error_calls"]) for part in parts),
        "recovery_excluded_calls": sum(int(part["recovery_excluded_calls"]) for part in parts),
        "recovery_rounds": [rounds for part in parts for rounds in part["recovery_rounds"]],
    }


def recovery_metrics(results: Sequence[EvalResult]) -> dict:
    """按调用方传入的有用例汇总；无错误 episode 时恢复率与平均恢复轮次无定义。

    调用方必须先剔除环境类和不可信结果，与本项目成本指标的口径一致。
    """
    items = list(results)
    observed = [
        item for item in items
        if all(getattr(item, field, None) is not None for field in RECOVERY_RESULT_FIELDS)
    ]
    error_episodes = sum(item.recovery_error_episodes for item in observed)
    recovered = sum(item.recovery_recovered_episodes for item in observed)
    rounds = [value for item in observed for value in (item.recovery_rounds or [])]
    cases = []
    for item in items:
        complete = all(getattr(item, field, None) is not None for field in RECOVERY_RESULT_FIELDS)
        errors = item.recovery_error_episodes if complete else None
        recovered_case = item.recovery_recovered_episodes if complete else None
        cases.append(
            {
                "case_id": item.case_id,
                "strict_passed": item.strict_passed,
                "observed": complete,
                "error_episodes": errors,
                "recovered_episodes": recovered_case,
                "error_calls": item.recovery_error_calls if complete else None,
                "excluded_calls": item.recovery_excluded_calls if complete else None,
                "recovery_rounds": list(item.recovery_rounds or []) if complete else None,
                "recovery_rate": round(recovered_case / errors * 100, 2) if errors else None,
            }
        )
    return {
        "observed_cases": len(observed),
        "unobserved_cases": len(items) - len(observed),
        "cases_with_errors": sum(1 for item in observed if item.recovery_error_episodes > 0),
        "error_episodes": error_episodes,
        "recovered_episodes": recovered,
        "unresolved_episodes": error_episodes - recovered,
        "error_calls": sum(item.recovery_error_calls for item in observed),
        "excluded_calls": sum(item.recovery_excluded_calls for item in observed),
        "recovery_rate": round(recovered / error_episodes * 100, 2) if error_episodes else None,
        "avg_recovery_rounds": round(sum(rounds) / len(rounds), 2) if rounds else None,
        "max_recovery_rounds": max(rounds) if rounds else None,
        "cases": cases,
    }
