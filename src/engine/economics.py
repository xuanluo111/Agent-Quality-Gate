"""T36 任务经济性：被测 Agent 的单位成本与延迟分位。

这里的成本只来自 `EvalResult` 上从 trace 透传的被测字段，不含裁判 token。
调用方必须先剔除环境类和不可信样本；本模块不修改通过率，也不生成模型排名。
"""

import math
from typing import Iterable, Optional

from src.models.schema import EvalResult


COST_THRESHOLD_FIELDS = (
    "max_tokens_per_success",
    "max_latency_per_success_ms",
    "max_latency_p95_ms",
    "max_rounds_per_success",
    "max_tool_calls_per_success",
)



def _per_success(total: Optional[float], successes: int) -> Optional[float]:
    if total is None or successes <= 0:
        return None
    return total / successes


def _p95(values: list[float]) -> Optional[float]:
    """最近秩 P95：排序后取第 ceil(0.95*n) 个，避免插值伪造样本。"""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


def _complete_sum(items: list[EvalResult], field: str) -> tuple[Optional[float], int]:
    values = [getattr(item, field, None) for item in items]
    available = [float(value) for value in values if value is not None]
    # 少一条都不能把部分成本当成整批成本，否则 ERS 会被人为压低。
    total = sum(available) if items and len(available) == len(items) else None
    return total, len(available)


def cost_metrics(results: Iterable[EvalResult]) -> dict:
    """汇总可信样本的被测成本；旧结果缺字段时显式留空，不补零冒充实测。"""
    items = list(results)
    tokens, token_samples = _complete_sum(items, "target_token_cost")
    latency, latency_samples = _complete_sum(items, "latency_ms")
    rounds, round_samples = _complete_sum(items, "round_count")
    calls, call_samples = _complete_sum(items, "tool_call_count")
    successes = sum(1 for item in items if item.strict_passed)

    attempt_latencies: list[float] = []
    for item in items:
        attempts = list(getattr(item, "attempts", None) or [])
        if attempts:
            values = [attempt.latency_ms for attempt in attempts if attempt.latency_ms is not None]
        else:
            values = [item.latency_ms] if item.latency_ms is not None else []
        attempt_latencies.extend(float(value) for value in values)

    return {
        "cost_scope": "trusted_target_attempts_excluding_environment_and_judge_tokens",
        "cost_samples": len(items),
        "cost_token_samples": token_samples,
        "cost_latency_samples": latency_samples,
        "cost_round_samples": round_samples,
        "cost_tool_call_samples": call_samples,
        "cost_attempt_samples": len(attempt_latencies),
        "strict_success_tasks": successes,
        "target_token_cost_total": tokens,
        "target_latency_ms_total": latency,
        "target_round_count_total": rounds,
        "target_tool_call_count_total": calls,
        "tokens_per_success": _per_success(tokens, successes),
        "latency_per_success_ms": _per_success(latency, successes),
        "rounds_per_success": _per_success(rounds, successes),
        "tool_calls_per_success": _per_success(calls, successes),
        "latency_p50_ms": _p95(attempt_latencies) if len(attempt_latencies) <= 1 else _percentile(attempt_latencies, 0.50),
        "latency_p95_ms": _p95(attempt_latencies),
        "cost_cases": [
            {
                "case_id": item.case_id,
                "strict_passed": item.strict_passed,
                "target_token_cost": item.target_token_cost,
                "latency_ms": item.latency_ms,
                "round_count": item.round_count,
                "tool_call_count": item.tool_call_count,
            }
            for item in items
        ],
    }


def _percentile(values: list[float], quantile: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * quantile
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def cost_threshold_reasons(metrics: dict, thresholds: dict) -> list[str]:
    """显式阈值否决；边界相等放行，只做阈值判断，不产生排序或综合分。"""
    configured = {key: thresholds.get(key) for key in COST_THRESHOLD_FIELDS if thresholds.get(key) is not None}
    if not configured:
        return []
    if not metrics.get("cost_samples"):
        return ["成本门禁已配置，但无可信成本样本，无法判定（失败关闭）"]

    checks = (
        ("max_tokens_per_success", "tokens_per_success", "每次 Strict 成功任务被测 Token"),
        ("max_latency_per_success_ms", "latency_per_success_ms", "每次 Strict 成功任务被测时延(ms)"),
        ("max_latency_p95_ms", "latency_p95_ms", "逐次尝试延迟 P95(ms)"),
        ("max_rounds_per_success", "rounds_per_success", "每次 Strict 成功任务轮次"),
        ("max_tool_calls_per_success", "tool_calls_per_success", "每次 Strict 成功任务工具调用数"),
    )
    reasons: list[str] = []
    for threshold_key, metric_key, label in checks:
        if threshold_key not in configured:
            continue
        value = metrics.get(metric_key)
        threshold = configured[threshold_key]
        if value is None:
            if metrics.get("strict_success_tasks") == 0 and metric_key != "latency_p95_ms":
                # 零成功时 ERS 无定义，由能力门禁判定；不伪造一个无穷大成本指标。
                continue
            reasons.append(f"{label}缺少完整实测数据，无法校验阈值 {threshold:g}（失败关闭）")
        elif value > threshold:
            reasons.append(f"{label} {value:.2f} 超过阈值 {threshold:g}（ERS 成本红线，不参与模型排名）")
    return reasons
